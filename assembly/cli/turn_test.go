package cli

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type turnGuard struct {
	guard.SecurityGuardPort
	checks        []map[string]any
	deny, errorAt int
}

func (g *turnGuard) ValidateBBXPaths(phase string, values map[string]any, cwd string, child *string, archive bool) (*string, error) {
	g.checks = append(g.checks, values)
	if len(g.checks) == g.deny {
		s := "denied"
		return &s, nil
	}
	if len(g.checks) == g.errorAt {
		return nil, io.ErrUnexpectedEOF
	}
	return nil, nil
}

type turnLedger struct {
	ledger.FactLedgerPort
	events []ledger.FactEventInput
	err    error
}

func (l *turnLedger) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	l.events = append(l.events, event)
	return "fixture-event", l.err
}

type turnRunner struct {
	runner.CodexRunnerPort
	requests []runner.TurnRequest
	after    func()
	result   runner.TurnResult
	err      error
}

func (r *turnRunner) RunTurn(req runner.TurnRequest, id *string) (runner.TurnResult, error) {
	r.requests = append(r.requests, req)
	if r.after != nil {
		r.after()
	}
	return r.result, r.err
}

type turnOCC struct {
	worktree.WorktreeOccPort
	path            string
	openError       error
	stopped, closed bool
}

func (o *turnOCC) CreateCowSandbox(repo string) (worktree.CowHandle, func() error, error) {
	return worktree.CowHandle{Checkout: o.path, MarkStopped: func() error { o.stopped = true; return nil }}, func() error { o.closed = true; return nil }, o.openError
}

func turnGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"}, args...)...)
	cmd.Env = []string{"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=" + os.DevNull, "PATH=" + os.Getenv("PATH"), "HOME=" + repo, "TMPDIR=" + os.TempDir()}
	data, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v %s", args, err, data)
	}
	return strings.TrimSpace(string(data))
}

func turnRepo(t *testing.T) string {
	t.Helper()
	root := runtimeenv.ResolvePath(t.TempDir())
	t.Setenv("HOME", root)
	t.Setenv("XDG_CACHE_HOME", root+"/cache")
	turnGit(t, root, "init", "-qb", "main")
	turnGit(t, root, "commit", "--allow-empty", "-qm", "initial")
	return root
}

func turnArgs(t *testing.T, repo, command string, args ...string) grammar.Namespace {
	t.Helper()
	parsed, err := grammar.Parse(append([]string{"bbx", command, repo}, args...))
	if err != nil {
		t.Fatal(err)
	}
	ns, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	return ns
}

func turnContainer(r *turnRunner) *container.RuntimeContainer {
	return &container.RuntimeContainer{Runner: r, Guard: &turnGuard{}, Ledger: &turnLedger{}}
}

func turnFailure(t *testing.T, err error, code string) *vocab.BbxError {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != code {
		t.Fatalf("wanted %s, got %T %v", code, err, err)
	}
	return failure
}

func turnFile(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
}

func turnContents(t *testing.T, path any) string {
	t.Helper()
	value, err := os.ReadFile(path.(string))
	if err != nil {
		t.Fatal(err)
	}
	return string(value)
}

func TestCLITurnContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/cliturn.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			OK, Unknown, Release bool
			Exit, Steps          int
			Text, Reason         string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) != 3 {
		t.Fatal("turn fixture", err)
	}
	repo := turnRepo(t)
	checkout := turnRepo(t)
	ns := turnArgs(t, repo, "exec", "--prompt-text", "Read", "--sandbox", "cow")
	for _, tc := range fixture.Cases {
		r := &turnRunner{result: runner.TurnResult{OK: tc.OK, ExitCode: tc.Exit, RawText: tc.Text, Reason: tc.Reason, StopUnconfirmed: tc.Unknown, Metrics: map[string]any{"step_count": tc.Steps}}}
		rt := turnContainer(r)
		occ := &turnOCC{path: checkout}
		rt.OCC = occ
		payload, code, err := HandleExec(t.Context(), rt, ns, nil)
		if err != nil || code != tc.Exit || payload["ok"] != tc.OK || payload["raw_text"] != tc.Text || payload["reason"] != tc.Reason || payload["metrics"].(map[string]any)["step_count"] != tc.Steps {
			t.Fatal(payload, code, err)
		}
		if !occ.closed || occ.stopped != tc.Release || len(r.requests) != 1 || r.requests[0].Sandbox != "cow" || r.requests[0].CWD != checkout || r.requests[0].Repo != repo || r.requests[0].Prompt != "Read" {
			t.Fatal(occ, r.requests)
		}
	}
}

func TestExecRequestAndOutput(t *testing.T) {
	repo := turnRepo(t)
	out := repo + "/answer.md"
	turnFile(t, out+".partial", "obsolete")
	turnFile(t, repo+"/prompt", "Read\r\nnow")
	turnFile(t, repo+"/instructions", "instructions")
	turnFile(t, repo+"/schema", "{\"type\":\"object\"}")
	model, session := "demo", "session"
	r := &turnRunner{result: runner.TurnResult{OK: true, SessionID: &session, Summary: "answer"}}
	rt := turnContainer(r)
	ns := turnArgs(t, repo, "exec", "--prompt", repo+"/prompt", "--instructions", repo+"/instructions", "--schema", repo+"/schema", "--out", out, "--model", model, "--multi-agent")
	ns.Values["session"] = session
	cancelled := false
	ctx := runner.WithTurnCancelCheck(t.Context(), func() bool { return cancelled })
	payload, code, err := HandleExec(ctx, rt, ns, nil)
	if err != nil || code != 0 || payload["session_id"] != session || payload["out"] != out || turnContents(t, out) != "answer" {
		t.Fatal(payload, code, err)
	}
	if _, err := os.Stat(out + ".partial"); !os.IsNotExist(err) {
		t.Fatal("partial file retained", err)
	}
	req := r.requests[0]
	if req.Prompt != "Read\nnow" || req.Role != runner.ExecRole || req.Sandbox != runner.DefaultExecSandbox || !req.MultiAgent || *req.SessionID != session || *req.Model != model || *req.Instructions != "instructions" || req.OutputSchema["type"] != "object" || req.CancelCheck() == true {
		t.Fatal(req)
	}
	cancelled = true
	if !req.CancelCheck() {
		t.Fatal("lost cancellation callback")
	}
	if checks := rt.Guard.(*turnGuard).checks; len(checks) != 2 || len(checks[1]) != 1 || checks[1]["out"] != out {
		t.Fatal(checks)
	}
}

func TestTurnInputRejections(t *testing.T) {
	repo := turnRepo(t)
	r := &turnRunner{}
	rt := turnContainer(r)
	out := repo + "/missing"
	bad := repo + "/bin"
	turnFile(t, bad, "\xff")
	schema := repo + "/array"
	turnFile(t, schema, "[]")
	for _, tc := range []struct {
		key   string
		value any
		code  string
	}{
		{"effort", "wrong", "INVALID_ARGUMENTS"}, {"prompt", out, "PROMPT_NOT_FOUND"}, {"prompt", bad, "INVALID_ARGUMENTS"},
		{"instructions", out, "INSTRUCTIONS_NOT_FOUND"}, {"schema", out, "INVALID_JSON_FILE"}, {"schema", schema, "INVALID_SCHEMA"},
		{"agy_session", "missing", "AGY_SESSION_NOT_FOUND"},
	} {
		ns := turnArgs(t, repo, "exec", "--prompt-text", "Read")
		ns.Values[tc.key] = tc.value
		if tc.key == "prompt" {
			ns.Values["prompt_text"] = nil
		}
		_, _, err := HandleExec(t.Context(), rt, ns, nil)
		turnFailure(t, err, tc.code)
	}
	for _, fn := range []func(context.Context, *container.RuntimeContainer, grammar.Namespace, io.Reader) (map[string]any, int, error){HandleExec, HandleConsult} {
		ns := turnArgs(t, repo, "consult", "--prompt-text", "-")
		rt.Guard = &turnGuard{deny: 1}
		_, _, err := fn(t.Context(), rt, ns, nil)
		turnFailure(t, err, "HOST_PATH_DISALLOWED")
	}
	rt.Guard = &turnGuard{}
	ns := turnArgs(t, repo, "consult", "--prompt-text", "-")
	_, _, err := HandleConsult(t.Context(), rt, ns, iotest.ErrReader(io.ErrUnexpectedEOF))
	if !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(err)
	}
	ns.Values["effort"] = "wrong"
	_, _, err = HandleConsult(t.Context(), rt, ns, nil)
	turnFailure(t, err, "INVALID_ARGUMENTS")
	if len(r.requests) != 0 {
		t.Fatal("turn launched despite invalid input")
	}
}

func TestCowFailureOwnership(t *testing.T) {
	repo := turnRepo(t)
	r := &turnRunner{err: io.ErrUnexpectedEOF}
	rt := turnContainer(r)
	ns := turnArgs(t, repo, "exec", "--prompt-text", "Read", "--sandbox", "cow")
	occ := &turnOCC{openError: io.ErrClosedPipe}
	rt.OCC = occ
	if _, _, err := HandleExec(t.Context(), rt, ns, nil); !errors.Is(err, io.ErrClosedPipe) || occ.closed {
		t.Fatal(err, occ)
	}
	occ.openError = nil
	occ.path = t.TempDir()
	turnGit(t, occ.path, "init", "-qb", "unborn")
	_, _, err := HandleExec(t.Context(), rt, ns, nil)
	turnFailure(t, err, "REPO_HEAD_UNAVAILABLE")
	if len(r.requests) != 0 || !occ.closed || !occ.stopped {
		t.Fatal("pre-launch ownership", occ)
	}
	occ = &turnOCC{path: repo}
	rt.OCC = occ
	if _, _, err := HandleExec(t.Context(), rt, ns, nil); !errors.Is(err, io.ErrUnexpectedEOF) || !occ.closed || occ.stopped {
		t.Fatal(err, occ)
	}
}

func TestConsultArchive(t *testing.T) {
	repo := turnRepo(t)
	ns := turnArgs(t, repo, "consult", "--prompt-text", "-")
	text := strings.Repeat("文", receipt.ConsultInlineTextBytes)
	r := &turnRunner{result: runner.TurnResult{OK: true, RawText: text}}
	rt := turnContainer(r)
	payload, code, err := HandleConsult(t.Context(), rt, ns, strings.NewReader("Read"))
	if err != nil || code != 0 || r.requests[0].Prompt != "Read" || payload["raw_text_truncated"] != true || turnContents(t, payload["out"]) != text || payload["summary"] != nil {
		t.Fatal("archive result", code, err)
	}
	if req := r.requests[0]; req.Role != runner.ExecRole || req.Sandbox != runner.SandboxReadOnly || req.SessionID != nil {
		t.Fatalf("consult must stay read-only and sessionless: %+v", req)
	}
	r.result = runner.TurnResult{OK: false, Summary: "partial", Metrics: map[string]any{"idle_for_sec": 3}}
	payload, code, err = HandleConsult(t.Context(), rt, ns, strings.NewReader("Read"))
	if err != nil || code != 1 || payload["idle_for_sec"] != 3 || payload["partial_output_bytes"] != 7 || turnContents(t, payload["partial_out"]) != "partial" || !strings.HasSuffix(payload["partial_out"].(string), ".md.partial") {
		t.Fatal(payload, code, err)
	}
	r.result = runner.TurnResult{ExitCode: 9}
	payload, code, err = HandleConsult(t.Context(), rt, ns, strings.NewReader("Read"))
	if err != nil || code != 9 || payload["partial_out"] != nil || payload["out"] != nil {
		t.Fatal(payload, code, err)
	}
	if err := archiveConsult(map[string]any{"ok": true}, "text", ".."); err == nil {
		t.Fatal("invalid archive directory accepted")
	}
	turnFile(t, repo+"/blocked", "file")
	t.Setenv("XDG_CACHE_HOME", repo+"/blocked")
	r.result.OK = true
	_, _, err = HandleConsult(t.Context(), rt, ns, strings.NewReader("Read"))
	turnFailure(t, err, "OUTPUT_WRITE_FAILED")
}

func TestHeadAfterTurn(t *testing.T) {
	repo := turnRepo(t)
	out := filepath.Join(repo, "answer.md")
	turnFile(t, out, "prior")
	ns := turnArgs(t, repo, "exec", "--prompt-text", "Read", "--out", out)
	event := "earlier-event"
	r := &turnRunner{result: runner.TurnResult{OK: true, RawText: "完整正文\n", PreflightEventID: &event}}
	rt := turnContainer(r)
	r.after = func() { turnGit(t, repo, "commit", "--allow-empty", "-qm", "advanced") }
	p, code, err := HandleExec(t.Context(), rt, ns, nil)
	if err != nil || code != 0 || p["repo_head_sha"] != nil || p["head_drifted"] != true || p["preflight_event_id"] != event {
		t.Fatal(p, code, err)
	}
	turnFile(t, out, "prior")
	r.after = func() { turnGit(t, repo, "symbolic-ref", "HEAD", "refs/heads/unborn") }
	_, _, err = HandleExec(t.Context(), rt, ns, nil)
	failure := turnFailure(t, err, "REPO_HEAD_UNAVAILABLE")
	if failure.Details["repo_head_sha"] != nil || failure.Details["preflight_event_id"] != nil || failure.Details["partial_output_bytes"] != len(r.result.RawText) ||
		turnContents(t, failure.Details["partial_out"]) != r.result.RawText || turnContents(t, out) != "prior" {
		t.Fatal(failure.Details)
	}
	_, _, err = HandleConsult(t.Context(), rt, turnArgs(t, repo, "consult", "--prompt-text", "Read"), nil)
	turnFailure(t, err, "REPO_HEAD_UNAVAILABLE")
	if len(r.requests) != 2 {
		t.Fatal("unborn repo started a turn")
	}
	turnGit(t, repo, "symbolic-ref", "HEAD", "refs/heads/main")
	rt.Guard = &turnGuard{deny: 2}
	_, _, err = HandleExec(t.Context(), rt, ns, nil)
	if e := turnFailure(t, err, "REPO_HEAD_UNAVAILABLE"); e.Details["output_error"] == nil {
		t.Fatal(e.Details)
	}
	if gitFailureDetail(nil, 128) != "git rev-parse exited with status 128" {
		t.Fatal("git status fallback")
	}
}

func TestExecOutputFailures(t *testing.T) {
	repo := turnRepo(t)
	out := repo + "/reply"
	ns := turnArgs(t, repo, "exec", "--prompt-text", "Read", "--out", out)
	r := &turnRunner{result: runner.TurnResult{OK: true, RawText: "answer"}}
	rt := turnContainer(r)
	if err := os.Mkdir(out+".partial", 0700); err != nil {
		t.Fatal(err)
	}
	_, _, err := HandleExec(t.Context(), rt, ns, nil)
	failure := turnFailure(t, err, "PARTIAL_CLEANUP_FAILED")
	if failure.Details["out"] != out || turnContents(t, out) != "answer" {
		t.Fatal(failure.Details)
	}
	r.result.OK = false
	_, _, err = HandleExec(t.Context(), rt, ns, nil)
	turnFailure(t, err, "OUTPUT_WRITE_FAILED")
	r.result.OK = true
	ns.Values["out"] = out + ".partial"
	_, _, err = HandleExec(t.Context(), rt, ns, nil)
	turnFailure(t, err, "OUTPUT_WRITE_FAILED")
	rt.Guard = &turnGuard{errorAt: 2}
	_, _, err = HandleExec(t.Context(), rt, ns, nil)
	if !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(err)
	}
}

func TestExecExplicitEmptyAGYSession(t *testing.T) {
	repo := turnRepo(t)
	r := &turnRunner{}
	ns := turnArgs(t, repo, "exec", "--prompt-text=q", "--agy-session=")
	_, code, err := HandleExec(t.Context(), turnContainer(r), ns, nil)
	turnFailure(t, err, "AGY_SESSION_NOT_FOUND")
	if code != 2 || len(r.requests) != 0 {
		t.Fatal("turn started with empty session", code)
	}
}
