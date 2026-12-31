package cli

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type submitPort struct {
	worktree.WorktreeOccPort
	orders []worktree.SubmitOptions
	result worktree.SubmitResult
	err    error
}

func (p *submitPort) Submit(repo string, opts worktree.SubmitOptions) (worktree.SubmitResult, error) {
	p.orders = append(p.orders, opts)
	return p.result, p.err
}

type submitCase struct {
	Argv                    []string
	Port                    worktree.SubmitResult
	Allow, Protect, Context []any
	ReadPins                []any `json:"read_pins"`
	Receipt                 map[string]any
}

func submitFixture(t *testing.T) submitCase {
	t.Helper()
	var f struct{ Cases []submitCase }
	dispatchFixture(t, "clisubmit", &f)
	tc := f.Cases[0]
	if err := tc.Port.Validate(); err != nil {
		t.Fatal(err)
	}
	return tc
}

func TestSubmitContract(t *testing.T) {
	tc := submitFixture(t)
	args := dispatchArgs(t, tc.Argv)
	port := &submitPort{result: tc.Port}
	rt := dispatchRuntime(port)
	launched := false
	launch := func(got *container.RuntimeContainer, repo string, result worktree.SubmitResult) (string, error) {
		if len(port.orders) != 1 || got != rt || repo != args.Values["repo"] || !reflect.DeepEqual(result, tc.Port) {
			t.Fatal("launch without registration")
		}
		launched = true
		return "", nil
	}
	payload, code, err := HandleSubmit(rt, args, nil, launch)
	if err != nil || code != 0 || !launched {
		t.Fatalf("%v %d %v", payload, code, err)
	}
	body, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	var decoded map[string]any
	if err := json.Unmarshal(body, &decoded); err != nil || !reflect.DeepEqual(decoded, tc.Receipt) {
		t.Fatal(decoded, err)
	}
	job := port.orders[0]
	item := job.Slices[0]
	scope := item["scope"].(map[string]any)
	if job.RequestID != tc.Port.RequestID || *job.MaxAttempts != vocab.IntegerOf(2) || *job.DefaultVerifyCmd != "go test" || item["slice_id"] != "s1" || item["intent"] != "task" ||
		!reflect.DeepEqual(scope["allowed"], tc.Allow) || !reflect.DeepEqual(scope["protected"], tc.Protect) || !reflect.DeepEqual(item["context_refs"], tc.Context) || !reflect.DeepEqual(item["read_pins"], tc.ReadPins) {
		t.Fatalf("incorrect single-slice transfer %+v", job)
	}
}

func gitFixture(t *testing.T, dir string, args ...string) {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = []string{"HOME=" + dir, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + dir, "GIT_CONFIG_NOSYSTEM=1"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %s %v", args, out, err)
	}
}

func TestSubmitSourcesAndProtection(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	brain := container.AGYBrainDir()
	if rel, err := filepath.Rel(root, brain); err != nil || !filepath.IsLocal(rel) {
		t.Fatal("test brain outside temporary home")
	}
	id := "12345678-1234-1234-1234-123456789abc"
	repo := filepath.Join(brain, id)
	if err := os.MkdirAll(repo, 0700); err != nil {
		t.Fatal(err)
	}
	gitFixture(t, repo, "init", "--quiet", "--template=")
	plan := filepath.Join(repo, "plan.md")
	prior := filepath.Join(repo, "prior.md")
	file := filepath.Join(repo, "slices.json")
	rows := []map[string]any{
		{"slice_id": "first", "spec": map[string]any{"scope": map[string]any{"protected": []any{"keep", "same"}}, "intent": "own", "verify_cmd": "go test", "agy_session_dir": id}},
		{"slice_id": "second", "plan": plan, "prior_review": prior},
	}
	data, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	for path, content := range map[string][]byte{plan: []byte("plan"), prior: []byte("prior"), file: data} {
		if err := os.WriteFile(path, content, 0600); err != nil {
			t.Fatal(err)
		}
	}
	gitFixture(t, repo, "add", "--", "plan.md", "prior.md", "slices.json")
	gitFixture(t, repo, "ls-files", "--error-unmatch", "--", "plan.md", "prior.md", "slices.json")
	a := dispatchArgs(t, []string{"submit", repo, "--branch", "feat/example", "--request-id", "req", "--plan", plan, "--prior-review", prior, "--slices-file", file, "--protect", `["same","extra"]`, "--intent", "default"})
	port := &submitPort{result: submitFixture(t).Port}
	rt := dispatchRuntime(port)
	launch := func(*container.RuntimeContainer, string, worktree.SubmitResult) (string, error) {
		return "handoff pending", nil
	}
	payload, code, err := HandleSubmit(rt, a, nil, launch)
	if err != nil || code != 0 || payload["job_host_diag_warning"] != "handoff pending" {
		t.Fatal(payload, code, err)
	}
	order := port.orders[0]
	first := order.Slices[0]["spec"].(map[string]any)
	second := order.Slices[1]
	if *order.AgySessionDir != repo || first["agy_session_dir"] != repo || first["intent"] != "own" || first["plan"] != plan || first["prior_review"] != prior ||
		second["intent"] != "default" || second["plan"] != plan || second["agy_session_dir"] != repo ||
		!reflect.DeepEqual(first["scope"].(map[string]any)["protected"], []any{"keep", "same", "extra"}) {
		t.Fatal(order)
	}
	event := rt.Ledger.(*dispatchLedger).events[0]
	if !event.IsAnomaly || event.AnomalyType != "TOOL_EXEC_ERROR" || event.RawDiag != "handoff pending" {
		t.Fatal(event)
	}
	a.Values["slices_file"] = nil
	a.Values["slices"] = "-"
	if _, _, err := HandleSubmit(rt, a, strings.NewReader(string(data)), launch); err != nil || !reflect.DeepEqual(port.orders[1], order) {
		t.Fatal("stdin/file disagreement", err)
	}
}

func TestRejectSubmitBeforeLaunch(t *testing.T) {
	tc := submitFixture(t)
	for _, change := range []struct {
		key  string
		v    any
		code string
	}{
		{"allow", nil, "INVALID_ARGUMENTS"}, {"verify_cmd", " ", "INVALID_ARGUMENTS"},
		{"slices", []any{nil}, "INVALID_SLICES"}, {"slices", "-", "INVALID_SLICES"},
		{"slices", []any{map[string]any{"scope": nil}}, "BAD_SLICE_SPEC"},
		{"slices", []any{map[string]any{"scope": map[string]any{"protected": []any{1}}}}, "BAD_SLICE_SPEC"},
		{"slices", []any{map[string]any{"plan": 10}}, "INVALID_SOURCE_FILE"},
		{"slices", []any{map[string]any{"agy_session_dir": 7}}, "AGY_SESSION_NOT_FOUND"},
		{"slices", []any{map[string]any{"agy_session_dir": "bad-id"}}, "AGY_SESSION_NOT_FOUND"},
		{"plan", "missing-file", "SOURCE_FILE_NOT_FOUND"}, {"prior_review", "missing-file", "SOURCE_FILE_NOT_FOUND"},
		{"max_attempts", "-1", "INVALID_ARGUMENTS"},
	} {
		port := &submitPort{}
		rt := dispatchRuntime(port)
		args := dispatchArgs(t, tc.Argv)
		args.Values[change.key] = change.v
		var fail *vocab.BbxError
		if _, _, err := HandleSubmit(rt, args, strings.NewReader("{}"), nil); !errors.As(err, &fail) || fail.Code != change.code || len(port.orders) != 0 {
			t.Errorf("%s=%v %v", change.key, change.v, err)
		}
	}
}

func TestDispatchDependencies(t *testing.T) {
	tc := submitFixture(t)
	port := &submitPort{result: tc.Port}
	rt := dispatchRuntime(port)
	a := dispatchArgs(t, tc.Argv)
	guard := rt.Guard.(*dispatchGuard)
	guard.rejectPaths = true
	if _, _, err := HandleSubmit(rt, a, nil, nil); err == nil {
		t.Fatal("repo path guard")
	}
	if err := prepareSlices(rt, a, ".", []map[string]any{{}}, submitSources{}); err == nil {
		t.Fatal("batch path guard")
	}
	guard.rejectPaths = false
	guard.rejectVerify = true
	if _, _, err := HandleSubmit(rt, a, nil, nil); err == nil {
		t.Fatal("verifier guard")
	}
	if err := prepareSlices(rt, grammar.Namespace{Values: map[string]any{}}, ".", []map[string]any{{}}, submitSources{}); err == nil {
		t.Fatal("missing verifier guard")
	}
	guard.rejectVerify = false
	if err := prepareSlices(rt, a, ".", []map[string]any{{"spec": true}}, submitSources{}); err != nil {
		t.Fatal(err)
	}
	a.Values["slices"] = "-"
	if _, _, err := HandleSubmit(rt, a, strings.NewReader("{"), nil); err == nil {
		t.Fatal("truncated stdin")
	}
	a.Values["slices"] = nil
	port.err = errors.New("registration failed")
	if _, _, err := HandleSubmit(rt, a, nil, nil); !errors.Is(err, port.err) {
		t.Fatal(err)
	}
	port.err = nil
	failed := errors.New("cannot launch")
	if _, _, err := HandleSubmit(rt, a, nil, func(*container.RuntimeContainer, string, worktree.SubmitResult) (string, error) { return "", failed }); !errors.Is(err, failed) {
		t.Fatal(err)
	}
	if _, _, err := submitReceipt(rt, a, make(chan int), "", time.Now()); err == nil {
		t.Fatal("invalid receipt")
	}
	if len(rt.Ledger.(*dispatchLedger).events) != 0 {
		t.Fatal("unexpected evidence after failure")
	}
}
