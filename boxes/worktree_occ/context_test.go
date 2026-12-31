package worktree_occ

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func contextFailure(t *testing.T, err error, code string) {
	t.Helper()
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Code != code {
		t.Fatalf("want %s, got %+v: %v", code, e, err)
	}
}

func contextAttempt(refs ...any) map[string]any {
	return map[string]any{"base_sha": "HEAD", "dynamic_read_pins": []any{}, "spec": map[string]any{"context_refs": refs}}
}

func contextPaths(attempt map[string]any) []string {
	var names []string
	for _, row := range attempt["dynamic_read_pins"].([]any) {
		names = append(names, row.(map[string]any)["path"].(string))
	}
	return names
}

func TestOCCContextContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_context.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Reads           []batchedits.ContextRead
			Encoded, Pinned string
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) != 1 {
		t.Fatal("missing frozen context result")
	}
	repo := frozenEditRepo(t)
	policy := modelpolicy.GetWorkerContextPolicy()
	for _, tc := range fixture.Cases {
		attempt := contextAttempt()
		got, err := SupplementContext(repo, attempt, tc.Reads, policy, 1, 0, nil)
		if err != nil || tc.Encoded != got || !slices.Equal(contextPaths(attempt), []string{tc.Pinned}) {
			t.Fatalf("got %q, %v, pins %+v", got, err, attempt)
		}
	}
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	run := map[string]any{"child_wt": repo}
	attempt := contextAttempt("src/code:2-2", "src/*", "future", "future", "src/code", "src/code:1-2")
	attempt["spec"].(map[string]any)["plan"] = filepath.Join(repo, "src/code")
	attempt["rebase_conflicts"] = []any{map[string]any{"path": "src/delete"}}
	packed, err := InitialContext(repo, state, run, attempt, policy)
	if err != nil {
		t.Fatal(err)
	}
	blocks := packed["context"].([]jsonstrict.Object)
	raw, err := EncodeContext(packed, policy.MaxInitialBytes)
	if err != nil || len(blocks) != 5 || !strings.Contains(raw, `"text":"2: b\n"`) ||
		!strings.Contains(raw, `"plan":"a\r\nb\n"`) || !strings.Contains(raw, `"missing_context_refs":["future"]`) ||
		!strings.Contains(raw, `"kind":"symlink"`) || !strings.Contains(raw, `"kind":"binary"`) || !strings.Contains(raw, `"symbols":[]`) {
		t.Fatalf("unexpected initial prompt %s %v", raw, err)
	}
	want := []string{"src/delete", "src/code", "src/link", "src/odd\tname\n", "src/raw"}
	if !slices.Equal(contextPaths(attempt), want) {
		t.Fatalf("unexpected pins: %v", attempt)
	}
	reads := []batchedits.ContextRead{{Path: "src/code", StartLine: 1, EndLine: 1}, {Path: "src/delete", StartLine: 1, EndLine: 1}}
	got, err := SupplementContext(repo, attempt, reads, policy, 1, 0, jsonstrict.Object{contextField("intent", "任务")})
	if err != nil || !strings.HasPrefix(got, `{"intent":"任务","context":[`) || !strings.Contains(got, `"text":"1: clear"`) || !slices.Equal(contextPaths(attempt), want) {
		t.Fatalf("supplement %s, %v, %v", got, err, attempt)
	}
}

func TestContextSourceLinesAndSymbols(t *testing.T) {
	source := "# header\fwith\u2028separators\r\ndef example():\r    return 1\n"
	lines := contextLines(source)
	if len(lines) != 3 || lines[1] != "def example():\r" {
		t.Fatalf("lines: %q", lines)
	}
	symbols := contextSymbols("a.py", source, lines)
	if len(symbols) != 1 || symbols[0].Name != "example" || symbols[0].StartLine != 2 || symbols[0].EndLine != 3 {
		t.Fatalf("symbols %+v", symbols)
	}
	record, _, err := contextBlock(batchedits.ContextRef{Path: "a.py"}, source, false, false)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := EncodeContext(record, 1024)
	if err != nil || !strings.Contains(encoded, `"symbols":[{"name":"example","start_line":2,"end_line":3}]`) {
		t.Fatalf("Python outline: %s %v", encoded, err)
	}
	fallback := "export async function 多语言() {}\nfn example\n"
	if got := contextSymbols("a.ts", fallback, contextLines(fallback)); len(got) != 2 || got[0].Name != "多语言" || got[1].EndLine != 2 {
		t.Fatalf("fallback %+v", got)
	}
	for _, tc := range []struct {
		ref   string
		clamp bool
	}{
		{"empty", false}, {"empty:1-99", true},
	} {
		ref, err := batchedits.ParseContextRef(tc.ref)
		if err != nil {
			t.Fatal(err)
		}
		record, _, err := contextBlock(ref, "", true, tc.clamp)
		encoded, _ := EncodeContext(record, 1024)
		if err != nil || encoded != `{"path":"empty","size":0,"line_count":0,"text":""}` {
			t.Fatalf("empty %q %v", encoded, err)
		}
	}
	if _, err := EncodeContext(make(chan int), 10); err == nil {
		t.Fatal("unsupported JSON")
	}
	if got, err := EncodeContext("字", 5); err != nil || got != "\"字\"" {
		t.Fatalf("compact UTF8: %s %v", got, err)
	}
	_, err = EncodeContext("字", 4)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
}

func TestContextAtomicFailure(t *testing.T) {
	repo := frozenEditRepo(t)
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	run := map[string]any{"child_wt": repo}
	policy := modelpolicy.GetWorkerContextPolicy()
	for _, tc := range []struct{ ref, code string }{
		{"src/code:2-9", "INVALID_CONTEXT_RANGE"}, {"notfound:1-2", "CONTEXT_NOT_FOUND"},
	} {
		attempt := contextAttempt("src/delete", tc.ref)
		_, err := InitialContext(repo, state, run, attempt, policy)
		contextFailure(t, err, tc.code)
		if len(contextPaths(attempt)) != 0 {
			t.Fatal("failed context published pins")
		}
	}
	if _, err := InitialContext(repo, state, run, contextAttempt("a:"), policy); err == nil {
		t.Fatal("invalid ref")
	}
	if _, err := InitialContext(filepath.Join(repo, "no-such-dir"), state, run, contextAttempt("missing"), policy); err == nil {
		t.Fatal("invalid git root")
	}
	if _, err := contextReferences(repo, "bad", []batchedits.ContextRef{{Path: "*"}}, nil); err == nil {
		t.Fatal("invalid base")
	}
	missing := contextAttempt()
	missing["rebase_conflicts"] = []any{map[string]any{"path": "absent"}}
	_, err := InitialContext(repo, state, run, missing, policy)
	contextFailure(t, err, "CONTEXT_NOT_FOUND")
	for _, tc := range []struct{ path, code string }{
		{"src/raw", "CONTEXT_NOT_TEXT"}, {"src/link", "CONTEXT_NOT_TEXT"}, {"src/code", "INVALID_CONTEXT_RANGE"},
	} {
		attempt := contextAttempt()
		reads := []batchedits.ContextRead{{Path: "src/delete", StartLine: 1, EndLine: 1}, {Path: tc.path, StartLine: 3, EndLine: 4}}
		_, err = SupplementContext(repo, attempt, reads, policy, 1, 0, nil)
		contextFailure(t, err, tc.code)
		if len(contextPaths(attempt)) != 0 {
			t.Fatal("partial supplement")
		}
	}
	reads := []batchedits.ContextRead{{Path: "src/code", StartLine: 1, EndLine: 2}}
	if _, err = SupplementContext(repo, contextAttempt(), []batchedits.ContextRead{{Path: "x"}}, policy, 1, 0, nil); err == nil {
		t.Fatal("invalid range")
	}
	bad := contextAttempt()
	bad["base_sha"] = "not-a-base"
	if _, err = SupplementContext(repo, bad, reads, policy, 1, 0, nil); err == nil {
		t.Fatal("unknown base")
	}
	if _, err = supplementEntries(repo, bad, reads, policy, 0, nil, map[string]Entry{"src/code": {Mode: "100644", OID: "missing"}}); err == nil {
		t.Fatal("missing blob")
	}
	_, err = SupplementContext(repo, contextAttempt(), reads, policy, 1, policy.MaxTotalReadBytes, nil)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
	_, err = SupplementContext(repo, contextAttempt(), reads, policy, policy.MaxContextRounds+1, 0, nil)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
	policy.MaxInlineBytes = 2
	_, err = InitialContext(repo, state, run, contextAttempt("src/code:1-1"), policy)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
	policy.MaxInitialBytes = 1
	_, err = InitialContext(repo, state, run, contextAttempt("src/code"), policy)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
}

func TestInitialRulesAndSources(t *testing.T) {
	repo := frozenEditRepo(t)
	if err := os.WriteFile(filepath.Join(repo, "AGENTS.md"), []byte("rules"), 0644); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"add", "AGENTS.md"}, {"-c", "user.name=test", "-c", "user.email=fixture@example.org", "commit", "-qm", "rules"}} {
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = []string{"HOME=" + repo, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + repo}
		if err := cmd.Run(); err != nil {
			t.Fatal(err)
		}
	}
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	run := map[string]any{"child_wt": repo}
	path := filepath.Join(t.TempDir(), "plan.md")
	if err := os.WriteFile(path, []byte("objective"), 0644); err != nil {
		t.Fatal(err)
	}
	policy := modelpolicy.GetWorkerContextPolicy()
	attempt := contextAttempt("AGENTS.md")
	spec := attempt["spec"].(map[string]any)
	spec["plan"] = path
	result, err := InitialContext(repo, state, run, attempt, policy)
	if err != nil || len(result["context"].([]jsonstrict.Object)) != 1 || result["documents"].(jsonstrict.Object)[0].Value != "objective" {
		t.Fatalf("initial %v %v", result, err)
	}
	for _, source := range []string{"src/raw", "missing", filepath.Dir(path)} {
		spec["prior_review"] = source
		_, err = InitialContext(repo, state, run, attempt, policy)
		contextFailure(t, err, "INVALID_CONTEXT_SOURCE")
	}
	_, err = externalObjective(objectiveSource{"plan", path}, repo, filepath.Dir(path), 20)
	contextFailure(t, err, "INVALID_CONTEXT_SOURCE")
	_, err = externalObjective(objectiveSource{"plan", path}, repo, state.WorkspaceRoot, 2)
	contextFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
	_, err = readObjective(strings.NewReader("\xff"), objectiveSource{}, 20)
	contextFailure(t, err, "INVALID_CONTEXT_SOURCE")
	if _, err = readObjective(iotest.ErrReader(io.ErrUnexpectedEOF), objectiveSource{}, 20); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("read error: %v", err)
	}
	if _, err = readExternalObjective(objectiveSource{"plan", path + ".gone"}, 20); !os.IsNotExist(err) {
		t.Fatalf("expected missing file after validation, got %v", err)
	}
}

func TestContextBatchProtocol(t *testing.T) {
	e := Entry{Mode: "100644", OID: "abc", Size: 3}
	for _, reply := range []string{"bogus\n", "abc blob 3\naa", "abc blob 3\naaaX", ""} {
		_, err := contextBatchEntry(io.Discard, bufio.NewReader(strings.NewReader(reply)), e)
		contextFailure(t, err, "GIT_FAILED")
	}
	var query bytes.Buffer
	text, err := contextBatchEntry(&query, bufio.NewReader(strings.NewReader("abc blob 3\naaa\n")), e)
	if err != nil || *text != "aaa" || query.String() != "abc\n" {
		t.Fatalf("query %q, reply %v, %v", query.String(), text, err)
	}
	r, w := io.Pipe()
	r.Close()
	_, err = contextBatchEntry(w, nil, e)
	w.Close()
	contextFailure(t, err, "GIT_FAILED")
	if text, err := ContextTextBlob("", Entry{Mode: "120000"}); text != nil || err != nil {
		t.Fatal("read symlink")
	}
	broken := func(Entry) (*string, error) { return nil, io.ErrUnexpectedEOF }
	ctx := initialContext{}
	if err := ctx.add(contextItem{entry: e}, broken); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(err)
	}
	if err := ctx.document(objectiveSource{path: "a"}, nil, broken, "", "", 1); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(err)
	}
}
