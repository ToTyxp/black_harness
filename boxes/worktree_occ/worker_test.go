package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func workerFixture(t *testing.T, repo string) *workerDispatch {
	t.Helper()
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	run := map[string]any{"child_wt": repo, "instance_id": "I", "run_id": "R", "goal": "goal", "branch_contract": map[string]any{"base_ref": "refs/heads/topic", "goal": "branch goal"}}
	item := map[string]any{"slice_id": "S", "generation": 2, "attempts_used": 0}
	spec := map[string]any{"intent": "task", "verify_cmd": "go test", "scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}, "context_refs": []any{"src/code"}, "plan": "src/delete"}
	attempt := map[string]any{"lease_id": "L", "base_sha": "HEAD", "round_id": "r1", "spec_version": 1, "spec": spec, "dynamic_read_pins": []any{}, "note": "note", "effort": "medium"}
	budget := runner.BudgetEnvelope{MaxAttempts: vocab.IntegerOf(2), MaxParallel: 1, MaxEffort: "high", AttemptID: "A"}
	if err := PrepareBudget(item, attempt, budget); err != nil {
		t.Fatal(err)
	}
	turn := func(request runner.TurnRequest) (runner.TurnResult, error) {
		return runner.TurnResult{OK: true, WorkerState: workerString("completed")}, nil
	}
	rounds := NewSliceRounds(turn, nil, func(string, runner.PoolBinding, string) error { return nil }, state.ConfigDir, nil)
	return &workerDispatch{rounds: rounds, repo: repo, state: state, run: run, item: item, attempt: attempt, save: func(*runner.TurnResult) error { return nil }}
}

func workerString(s string) *string { return &s }

func TestOCCWorkerContract(t *testing.T) {
	t.Run("interrupted callback", testWorkerInterruption)
	fixture, err := ReadJSON("../../tests/fixtures/occ_worker.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 1 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing worker cases")
	}
	for _, row := range cases {
		tc := roundObject(row)
		w := workerDispatch{attempt: map[string]any{"reason": tc["reason"]}}
		turn := w.dispatch()
		if turn.OK || turn.Reason != tc["reason"] || turn.Phase != tc["phase"] || turn.ExitCode != tc["exit_code"] || turn.Detail != tc["detail"] {
			t.Fatalf("expected rejection, got %+v", turn)
		}
	}
	repo := frozenEditRepo(t)
	w := workerFixture(t, repo)
	var keys []string
	var previousIDs []string
	w.save = func(previous *runner.TurnResult) error {
		if previous != nil {
			previousIDs = append(previousIDs, *previous.TurnID)
		}
		return nil
	}
	w.rounds.bindLease = func(root string, b runner.PoolBinding, key string) error {
		if root != repo || b.LeaseID != "L" || b.Generation != 2 {
			t.Fatalf("binding: %q %+v", root, b)
		}
		keys = append(keys, key)
		return nil
	}
	calls := 0
	var firstBind func(runner.PoolBinding) error
	w.rounds.workerTurn = func(req runner.TurnRequest) (runner.TurnResult, error) {
		calls++
		binding := runner.PoolBinding{LeaseID: "L", Generation: 2, PoolInstanceID: "pool", ThreadID: workerString("thread"), TurnID: workerString("turn")}
		if req.Sandbox != "readonly" || req.Role != "worker" || req.Instructions == nil || !strings.Contains(*req.Instructions, "1-based inclusive") || req.OutputSchema == nil {
			t.Fatalf("unsafe request: %+v", req)
		}
		if calls == 1 {
			if !strings.HasPrefix(req.Prompt, `{"instance_id":"I","base_sha":"HEAD","branch_goal":"branch goal","plan_role":"background_only","documents":{"plan":"clear"},"run_id":"R","slice_id":"S"`) ||
				!strings.Contains(req.Prompt, `"text":"1: a\r\n2: b\n"`) || req.ExpectedPoolInstanceID != nil || req.SessionID != nil {
				t.Fatalf("prompt %s", req.Prompt)
			}
			firstBind = req.OnPoolBinding
			if err := req.ConfirmStart("A"); err != nil {
				t.Fatal(err)
			}
			if err := req.OnPoolBinding(binding); err != nil {
				t.Fatal(err)
			}
			return runner.TurnResult{OK: true, SessionID: workerString("thread"), WorkerState: workerString("need_context"), Reads: []batchedits.ContextRead{{Path: "src/delete", StartLine: 1, EndLine: 2}}}, nil
		}
		if calls != 2 || req.Budget.AttemptID != "A:ctx1" || req.Budget.MaxAttempts != vocab.IntegerOf(1) || *req.SessionID != "thread" || *req.ExpectedPoolInstanceID != "pool" ||
			!strings.Contains(req.Prompt, `"text":"1: clear"`) || !strings.Contains(req.Prompt, `"intent":"task"`) {
			t.Fatalf("continuation %+v", req)
		}
		binding.TurnID = workerString("turn-2")
		if err := req.OnPoolBinding(binding); err != nil {
			t.Fatal(err)
		}
		return runner.TurnResult{OK: true, SessionID: workerString("thread"), WorkerState: workerString("completed")}, nil
	}
	got := w.dispatch()
	if !got.OK || !slices.Equal(keys, []string{"A", "A:ctx1"}) || !slices.Equal(previousIDs, []string{"turn"}) ||
		Charged(w.attempt) != 1 || AllAttemptStates(w.attempt)["A:ctx1"] != "started" {
		t.Fatalf("turn %+v attempt %+v keys %v previous %v", got, w.attempt, keys, previousIDs)
	}
	roundFailure(t, firstBind(runner.PoolBinding{}), "LEASE_MISMATCH")
}

func testWorkerInterruption(t *testing.T) {
	init, repo := engineRepo(t)
	var event runner.TurnResult
	events := &worktree.WorkerEvents{
		Preflight: func(string, string) (string, error) { return "fixed", nil },
		Finish: func(_ string, turn runner.TurnResult, _ float64, _ *string) (string, error) {
			event = turn
			return "recorded", nil
		},
	}
	calls := 0
	e := NewWorktreeOccEngine(func(runner.TurnRequest) (runner.TurnResult, error) {
		calls++
		return runner.TurnResult{}, errors.New("fixed failure")
	}, EngineOptions{ConfigDir: init.ConfigDir, WorkerEvents: events})
	id, sid := "example", "direct"
	_, err := e.BatchInit(repo, worktree.BatchInitOptions{Branch: "task", RunID: &id, Slices: []map[string]any{{
		"slice_id": sid, "intent": "Create result", "scope": map[string]any{"allowed": []string{"result"}}, "verify_cmd": "test -s result",
	}}})
	stateMust(t, err)
	result, err := e.RunSlice(repo, id, sid, worktree.RunSliceOptions{})
	stateMust(t, err)
	status, err := e.Status(repo, worktree.StatusOptions{RunID: &id, SliceID: &sid})
	stateMust(t, err)
	saved := Latest(rowMap(rowMap(rowMap(status["run"])["slices"])[sid]))
	for _, attempt := range []map[string]any{result, saved} {
		turn := rowMap(attempt["turn"])
		if turn["phase"] != "turn" || turn["exit_code"] != vocab.TempFailureExitCode || turn["reason"] != "TURN_INTERRUPTED" ||
			turn["detail"] != "fixed failure" || turn["start_unknown"] != true || turn["preflight_event_id"] != "recorded" {
			t.Errorf("unexpected interrupted turn: %+v", turn)
		}
	}
	if calls != 1 || event.Phase != "turn" || event.Reason != "TURN_INTERRUPTED" || !event.StartUnknown {
		t.Fatalf("calls=%d event=%+v", calls, event)
	}
}

func TestWorkerPromptAndDirectoryErrors(t *testing.T) {
	repo := frozenEditRepo(t)
	w := workerFixture(t, repo)
	policy := modelpolicy.GetWorkerContextPolicy()
	spec := roundObject(w.attempt["spec"])
	delete(spec, "plan")
	spec["intent"] = ""
	w.attempt["rebase_conflicts"] = []any{map[string]any{"path": "src/code"}}
	prompt, err := workerPrompt(repo, w.state, w.run, w.item, w.attempt, policy)
	if err != nil || strings.Contains(prompt, `"intent"`) || !strings.Contains(prompt, `"goal":"goal"`) ||
		!strings.Contains(prompt, `"rebase_conflicts"`) {
		t.Fatalf("prompt %v: %s", err, prompt)
	}
	tiny := workerFixture(t, repo)
	tiny.attempt["note"] = strings.Repeat("x", policy.MaxInitialBytes)
	_, err = workerPrompt(repo, tiny.state, tiny.run, tiny.item, tiny.attempt, policy)
	roundFailure(t, err, "CONTEXT_ROUNDS_EXCEEDED")
	if len(contextPaths(tiny.attempt)) > 0 {
		t.Fatal("published pins despite prompt limit")
	}
	malformed := workerFixture(t, repo)
	roundObject(malformed.attempt["spec"])["edits"] = []any{make(chan int)}
	if _, err := workerPrompt(repo, malformed.state, malformed.run, malformed.item, malformed.attempt, policy); err == nil {
		t.Fatal("unserializable edit accepted")
	}
	bad := workerFixture(t, repo)
	roundObject(bad.attempt["spec"])["context_refs"] = []any{"bad:1"}
	if turn := bad.dispatch(); turn.OK || Charged(bad.attempt) != 0 {
		t.Fatalf("bad context charged: %+v", turn)
	}
	stale := workerFixture(t, repo)
	stale.attempt["base_sha"] = "missing"
	if turn := stale.dispatch(); turn.OK || turn.Phase != "git" {
		t.Fatalf("stale base: %+v", turn)
	}
	dirty := workerFixture(t, repo)
	dir, err := workerDirectory(dirty.state)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(dir, "leaked"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if turn := dirty.dispatch(); turn.Reason != "WORKER_PATH_DENY" {
		t.Fatalf("dirty worker accepted: %+v", turn)
	}
	dirty.state.WorkspaceRoot = filepath.Join(dir, "leaked")
	if _, err := workerDirectory(dirty.state); err == nil {
		t.Fatal("file as workspace")
	}
}

func TestWorkerFailureBoundaries(t *testing.T) {
	repo := frozenEditRepo(t)
	w := workerFixture(t, repo)
	w.attempt["budget"] = map[string]any{"max_attempts": "invalid"}
	if got := w.dispatch(); got.Reason != "INVALID_CONTEXT" {
		t.Fatal(got)
	}
	w = workerFixture(t, repo)
	w.save = func(*runner.TurnResult) error { return os.ErrPermission }
	if got := w.dispatch(); got.Reason != "BUDGET_WRITE_FAILED" {
		t.Fatal(got)
	}
	for _, tc := range []struct {
		reason, phase string
		reply         runner.TurnResult
		err           error
	}{
		{"TURN_INTERRUPTED", "turn", runner.TurnResult{}, os.ErrClosed},
		{"REJECT", "preflight", runner.TurnResult{}, vocab.NewError("preflight", "REJECT", "")},
		{"POOL_BINDING_MISMATCH", "lease", runner.TurnResult{OK: true, WorkerState: workerString("need_context")}, nil},
		{"INVALID_WORKER_RECEIPT", "worker", runner.TurnResult{OK: true, WorkerState: workerString("blocked"), Edits: []batchedits.BatchEdit{{Op: "delete", Path: "a"}}}, nil},
	} {
		w = workerFixture(t, repo)
		w.rounds.workerTurn = func(runner.TurnRequest) (runner.TurnResult, error) { return tc.reply, tc.err }
		if got := w.dispatch(); got.OK || got.Reason != tc.reason || got.Phase != tc.phase {
			t.Fatalf("expected %s got %+v", tc.reason, got)
		}
	}
	for _, tc := range []struct {
		reason string
		reads  []batchedits.ContextRead
	}{
		{"INVALID_WORKER_RECEIPT", nil},
		{"CONTEXT_NOT_TEXT", []batchedits.ContextRead{{Path: "src/raw", StartLine: 1, EndLine: 1}}},
	} {
		w = workerFixture(t, repo)
		w.rounds.workerTurn = func(req runner.TurnRequest) (runner.TurnResult, error) {
			binding := runner.PoolBinding{LeaseID: "L", Generation: 2, PoolInstanceID: "pool", ThreadID: workerString("thread"), TurnID: workerString("turn")}
			if err := req.OnPoolBinding(binding); err != nil {
				t.Fatal(err)
			}
			return runner.TurnResult{OK: true, WorkerState: workerString("need_context"), SessionID: binding.ThreadID, Reads: tc.reads}, nil
		}
		if got := w.dispatch(); got.OK || got.Reason != tc.reason {
			t.Fatalf("expected %s got %+v", tc.reason, got)
		}
	}
	w = workerFixture(t, repo)
	w.rounds.bindLease = func(string, runner.PoolBinding, string) error { return os.ErrPermission }
	w.rounds.workerTurn = func(req runner.TurnRequest) (runner.TurnResult, error) {
		req.Budget.MaxAttempts = vocab.IntegerOf(99)
		if key, err := req.ReserveAttempt("A"); err != nil || key != "A:2" {
			t.Fatalf("tier two %q %v", key, err)
		}
		if _, err := req.ReserveAttempt("A:2"); err == nil {
			t.Fatal("caller enlarged budget")
		}
		binding := runner.PoolBinding{LeaseID: "L", Generation: 2, PoolInstanceID: "pool", ThreadID: workerString("thread"), TurnID: workerString("turn")}
		if err := req.OnPoolBinding(binding); !errors.Is(err, os.ErrPermission) {
			t.Fatal(err)
		}
		return runner.TurnResult{OK: true, WorkerState: workerString("completed")}, nil
	}
	if got := w.dispatch(); !got.OK {
		t.Fatal(got)
	}
}
