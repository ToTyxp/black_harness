package worktree_occ

import (
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
)

func roundTestExecution(t *testing.T) *roundExecution {
	t.Helper()
	req, run, item, attempt, snapshot := roundLeaseInput(t)
	req.Repo = t.TempDir()
	req.State.Primary = req.Repo
	req.State.ConfigDir = t.TempDir()
	run["child_wt"] = req.Repo
	run["goal"] = "contract"
	run["base_sha"] = "base"
	run["state"] = "OPEN"
	run["closed"] = false
	item["ready"] = true
	item["base_sha"] = "base"
	item["head_sha"] = "base"
	item["spec_version"] = 1
	item["staged_oid"] = nil
	item["pending_stage"] = nil
	item["pending_recast"] = nil
	spec := roundObject(item["spec"])
	spec["intent"] = "example"
	spec["verify_cmd"] = "go test"
	spec["context_refs"] = []any{}
	spec["edits"] = []any{map[string]any{"op": "create", "path": "src/code", "new": "first"}}
	if _, err := SaveRun(req.State, run); err != nil {
		t.Fatal(err)
	}
	rounds := NewSliceRounds(nil, nil, nil, req.State.ConfigDir, nil)
	return &roundExecution{
		RoundRequest: req, SliceRounds: rounds, run: run, item: item, attempt: attempt,
		ops: roundOps{
			checkInstance: func(*State, string, string) (worktree.BranchInstanceSnapshot, error) { return snapshot, nil },
			settleImport:  func(string, *State, map[string]any, map[string]any, map[string]any) error { return nil },
			recastReady:   func(string, *State, map[string]any, string, map[string]any, func(string) error) error { return nil },
			receipt: func(_ string, _ *State, _, _ string, attempt map[string]any, _ bool) (map[string]any, error) {
				return attempt, nil
			},
			export: func(_ string, _, _, _ map[string]any, edits []batchedits.BatchEdit, _ string) (string, error) {
				if len(edits) != 1 || edits[0].Path != "src/code" {
					t.Fatalf("export %+v", edits)
				}
				return "candidate", nil
			},
			importCandidate: func(string, map[string]any, map[string]any, map[string]any) (map[string]any, error) {
				return map[string]any{"fence_ok": true, "head_sha": "candidate"}, nil
			},
			verify: func(_, oid, command string) worktree.VerifyResult {
				if oid != "candidate" || command != "go test" {
					t.Fatalf("unexpected verifier %s %s", oid, command)
				}
				return worktree.VerifyResult{OK: true, Command: command}
			},
		},
	}
}

func TestOCCRoundExecutionContract(t *testing.T) {
	x := roundTestExecution(t)
	fixture, err := ReadJSON("../../tests/fixtures/occ_round_execution.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 2 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing round execution cases")
	}
	for _, raw := range cases {
		tc := roundObject(raw)
		invalid := *x
		invalid.MaxAttempts = vocab.IntegerOf(tc["max_attempts"].(int))
		invalid.Model = roundOption(tc["model"])
		_, err := invalid.execute()
		var e *vocab.BbxError
		if !errors.As(err, &e) || e.Phase != "run" || e.Code != tc["code"] || e.Message != tc["message"] {
			t.Fatalf("invalid preflight %+v got %+v", tc, err)
		}
	}
	result, err := x.execute()
	if err != nil || result["ok"] != true || result["fence_ok"] != true || result["pinned_oid"] != "candidate" || result["state"] != "finished" {
		t.Fatalf("expected audited inline completion: %+v %v", result, err)
	}
}
func roundSaveFixture(t *testing.T, x *roundExecution) {
	t.Helper()
	if _, err := SaveRun(x.State, x.run); err != nil {
		t.Fatal(err)
	}
}

func TestOCCRoundExecStartFailures(t *testing.T) {
	cases := []struct {
		name   string
		change func(*roundExecution)
	}{
		{"invalid lock", func(x *roundExecution) { x.RunID = "../bad" }},
		{"absent run", func(x *roundExecution) { x.RunID = "missing" }},
		{"missing item", func(x *roundExecution) { x.SID = "other" }},
		{"busy", func(x *roundExecution) { x.item["rounds"] = []any{x.attempt}; roundSaveFixture(t, x) }},
		{"invalid owner", func(x *roundExecution) { x.LeaseID = workerString("bad") }},
		{"manual denied", func(x *roundExecution) { x.item["reservation"] = true; roundSaveFixture(t, x) }},
		{"recast fails", func(x *roundExecution) {
			x.ops.recastReady = func(string, *State, map[string]any, string, map[string]any, func(string) error) error {
				return os.ErrPermission
			}
		}},
		{"effort", func(x *roundExecution) { x.Effort = workerString("bad") }},
		{"invalid rebase", func(x *roundExecution) { x.item["pending_f3_rebase"] = map[string]any{}; roundSaveFixture(t, x) }},
		{"expected round", func(x *roundExecution) { x.ExpectRound = requestedRound("1") }},
		{"interrupted", func(x *roundExecution) {
			delete(x.attempt, "owner_pid")
			x.item["rounds"] = []any{x.attempt}
			roundSaveFixture(t, x)
		}},
		{"incomplete recovery", func(x *roundExecution) {
			delete(x.attempt, "owner_pid")
			x.item["rounds"] = []any{x.attempt}
			x.Continuation = true
			x.ops.settleImport = func(string, *State, map[string]any, map[string]any, map[string]any) error { return os.ErrClosed }
			roundSaveFixture(t, x)
		}},
		{"settling", func(x *roundExecution) {
			x.ops.settleImport = func(string, *State, map[string]any, map[string]any, map[string]any) error { return os.ErrPermission }
		}},
		{"missing instance", func(x *roundExecution) {
			x.ops.checkInstance = func(*State, string, string) (worktree.BranchInstanceSnapshot, error) {
				return worktree.BranchInstanceSnapshot{}, os.ErrNotExist
			}
		}},
		{"rebase denied", func(x *roundExecution) {
			x.RebaseTarget = true
			x.ops.rebasePrepare = func(string, map[string]any, map[string]any, worktree.BranchInstanceSnapshot) (map[string]any, error) {
				return nil, os.ErrPermission
			}
		}},
		{"unmatched session", func(x *roundExecution) {
			x.Findings = workerString("retry")
			x.item["session_id"] = "expired"
			roundSaveFixture(t, x)
		}},
		{"reverify absent", func(x *roundExecution) { x.Reverify = true }},
		{"scope malformed", func(x *roundExecution) {
			roundObject(x.item["spec"])["scope"] = map[string]any{"allowed": []any{"../bad"}}
			roundSaveFixture(t, x)
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			x := roundTestExecution(t)
			tc.change(x)
			if got, err := x.execute(); err == nil || got != nil {
				t.Fatalf("expected start failure, got %+v, %v", got, err)
			}
		})
	}
}

func requestedRound(n json.Number) *json.Number { return &n }

func TestOCCRoundExecPendingStage(t *testing.T) {
	x := roundTestExecution(t)
	x.AutoStage, x.Reverify = true, true
	x.attempt["state"] = "finished"
	x.attempt["pinned_oid"] = "pending"
	x.item["pending_stage"] = "pending"
	x.item["rounds"] = []any{x.attempt}
	roundSaveFixture(t, x)
	x.ExpectRound = requestedRound("2")
	_, err := x.execute()
	roundFailure(t, err, "ROUND_CONFLICT")
	x.ExpectRound = requestedRound("1")
	if _, err = x.resumeStage("wrong"); err == nil || !strings.Contains(err.Error(), "Pending stage") {
		t.Fatalf("stage mismatch %v", err)
	}
	x.ops.stage = func(string, *State, string, string) (map[string]any, error) { return nil, os.ErrPermission }
	if _, err = x.resumeStage("pending"); !errors.Is(err, os.ErrPermission) {
		t.Fatal(err)
	}
	x.ops.stage = func(string, *State, string, string) (map[string]any, error) {
		return map[string]any{"staged": true}, nil
	}
	got, err := x.execute()
	if err != nil || got["resumed_pending_stage"] != true || got["staged"] != true {
		t.Fatalf("stage: %+v %v", got, err)
	}
}

func TestOCCRoundExecResumeAndReverify(t *testing.T) {
	x := roundTestExecution(t)
	x.item["session_id"] = "session"
	x.attempt["session_id"] = "session"
	x.attempt["state"] = "finished"
	x.attempt["pinned_oid"] = "head"
	x.attempt["fence_ok"] = true
	x.attempt["turn"] = map[string]any{"ok": true, "worker_state": "completed"}
	x.item["head_sha"] = "head"
	x.item["rounds"] = []any{x.attempt}
	x.ops.reuse = func(item, a map[string]any) error { a["pinned_oid"] = item["head_sha"]; return nil }
	x.Reverify = true
	if err := x.initAttempt(false, nil, false); err != nil || x.attempt["dispatch_kind"] != "reverify" || x.attempt["pinned_oid"] != "head" {
		t.Fatalf("reuse: %+v, %v", x.attempt, err)
	}
	x.Reverify = false
	x.item["pending_rebase"] = map[string]any{"target_tip": "base2"}
	x.ops.inheritPins = func(a, source map[string]any, resolved []string) error {
		a["inherited"] = resolved
		return nil
	}
	if err := x.initAttempt(true, map[string]any{"rebase_conflicts": []any{map[string]any{"path": "src/code"}}}, true); err != nil || x.attempt["base_sha"] != "base2" || x.attempt["inherited"].([]string)[0] != "src/code" {
		t.Fatalf("inherit: %+v %v", x.attempt, err)
	}
	x.item["pending_f3_rebase"] = map[string]any{}
	if err := x.initAttempt(true, nil, true); err == nil {
		t.Fatal("conflicting rebase state")
	}
	delete(x.item, "pending_f3_rebase")
	delete(x.item, "pending_rebase")
	x.WorkRetry = true
	source := Latest(x.item)
	source["recovery_error"] = map[string]any{"phase": "audit", "code": "REBUILD", "error": "lost"}
	roundFailure(t, x.start(), "REBUILD")
	delete(source, "recovery_error")
	x.item["recovery"] = map[string]any{}
	if err := x.start(); err != nil || roundText(x.attempt["findings"]) == "" || x.item["generation"] != 3 {
		t.Fatalf("retry %+v %v", x.attempt, err)
	}
}

func TestOCCRoundExecInterruptedRecovery(t *testing.T) {
	x := roundTestExecution(t)
	delete(x.attempt, "owner_pid")
	x.attempt["pinned_oid"] = "prior"
	x.item["rounds"] = []any{x.attempt}
	x.Continuation = true
	if err := x.start(); err != nil || x.attempt["round_id"] != "r2" {
		t.Fatalf("interrupted: %+v %v", x.attempt, err)
	}
	first := roundObject(x.item["rounds"].([]any)[0])
	if first["state"] != "finished" || first["reason"] != "ROUND_INTERRUPTED" || roundObject(first["turn"])["phase"] != "turn" {
		t.Fatal(first)
	}
	x = roundTestExecution(t)
	x.attempt["pinned_oid"] = "prior"
	x.attempt["turn"] = map[string]any{"phase": "git_fence"}
	x.item["rounds"] = []any{x.attempt}
	x.ops.importCandidate = func(string, map[string]any, map[string]any, map[string]any) (map[string]any, error) {
		return nil, vocab.NewError("audit", "DENIED", "no")
	}
	if err := x.recover(x.attempt); err != nil || roundObject(Latest(x.item)["recovery_error"])["code"] != "DENIED" || roundObject(Latest(x.item)["turn"])["phase"] != "git_fence" {
		t.Fatalf("audit persistence %v", err)
	}
	x.item["pending_rebase"] = map[string]any{"target_tip": "rebasing"}
	x.ops.pendingExport = func(string, map[string]any, map[string]any, bool) (map[string]any, error) { return nil, os.ErrClosed }
	if err := x.recover(x.attempt); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("expected rebase failure %v", err)
	}
	x.item["pending_f3_rebase"] = map[string]any{}
	if _, err := x.audit(x.attempt); err == nil {
		t.Fatal("invalid pending rebase accepted")
	}
	x.attempt["owner_pid"] = os.Getpid()
	x.attempt["lease_id"] = "bad"
	roundFailure(t, x.persist(x.run, x.item, x.attempt, true, nil, false), "LEASE_MISMATCH")
	delete(x.attempt, "lease_id")
	if err := x.persist(x.run, x.item, x.attempt, true, nil, false); err == nil {
		t.Fatal("invalid pending state")
	}
	delete(x.item, "pending_f3_rebase")
	x.ops.rebaseFinish = func(string, map[string]any, map[string]any, map[string]any) error { return os.ErrPermission }
	if err := x.persist(x.run, x.item, x.attempt, true, nil, false); !errors.Is(err, os.ErrPermission) {
		t.Fatalf("finish %v", err)
	}
}

func TestOCCRoundExecAuditFail(t *testing.T) {
	x := roundTestExecution(t)
	x.ops.importCandidate = func(string, map[string]any, map[string]any, map[string]any) (map[string]any, error) {
		return nil, vocab.NewError("audit", "MISMATCH", "bad")
	}
	result, err := x.execute()
	if err != nil || result["reason"] != "MISMATCH" || result["fence_ok"] != false || result["failure"] == nil {
		t.Fatalf("%+v %v", result, err)
	}
	x = roundTestExecution(t)
	x.ops.export = func(string, map[string]any, map[string]any, map[string]any, []batchedits.BatchEdit, string) (string, error) {
		return "", os.ErrPermission
	}
	if result, err = x.execute(); result != nil || !errors.Is(err, os.ErrPermission) {
		t.Fatalf("expected permission error %+v %v", result, err)
	}
	x = roundTestExecution(t)
	roundObject(x.attempt["spec"])["edits"] = []any{}
	if err = x.runAttempt(); err == nil {
		t.Fatal("accepted empty edits")
	}
	x = roundTestExecution(t)
	x.attempt["replay_tree"] = "tree"
	if turn, err := x.dispatchTurn(); err != nil || !turn.OK || turn.Phase != "turn" {
		t.Fatalf("replay phase=%q ok=%v err=%v", turn.Phase, turn.OK, err)
	}
	x.attempt["turn"] = map[string]any{"start_unknown": true}
	roundFailure(t, x.verifyCandidate(runner.TurnResult{}), "RESULT_UNKNOWN")
	x.attempt["turn"] = map[string]any{}
	x.ops.reuse = func(map[string]any, map[string]any) error { return os.ErrClosed }
	if err := x.verifyCandidate(runner.TurnResult{WorkerState: workerString("blocked")}); !errors.Is(err, os.ErrClosed) {
		t.Fatal(err)
	}
	x.RunID = "missing"
	if err := x.save(false, nil); err == nil {
		t.Fatal("unknown run")
	}
	if err := x.verifyCandidate(runner.TurnResult{}); err == nil {
		t.Fatal("failed to save")
	}
	if err := x.exportCandidate(runner.TurnResult{}); err == nil {
		t.Fatal("exported missing run")
	}
}

func TestOCCRoundExecCandidateOwnership(t *testing.T) {
	x := roundTestExecution(t)
	x.SID = "other"
	if err := x.save(false, nil); err == nil {
		t.Fatal("missing slice")
	}
	x.SID = "S"
	roundFailure(t, x.save(false, nil), "ROUND_CONFLICT")
	if _, err := x.begin(); err != nil {
		t.Fatal(err)
	}
	if err := x.verifyCandidate(runner.TurnResult{ExitCode: 1}); err != nil || x.attempt["verify"] != nil {
		t.Fatalf("empty worker result was verified: %v", err)
	}
	x.attempt["conflict_tree"] = "tree"
	x.attempt["rebase_conflicts"] = []any{map[string]any{"path": "src/code"}}
	x.attempt["prior_deliverables"] = []any{map[string]any{"path": "prior"}}
	x.attempt["turn"] = map[string]any{"deliverables": []any{}}
	for _, edits := range [][]batchedits.BatchEdit{nil, {{Op: "create", Path: "src/code"}}, {{Op: "edit", Path: "other"}}} {
		roundFailure(t, x.exportCandidate(runner.TurnResult{Edits: edits}), "INVALID_CONFLICT_RESOLUTION")
	}
	edits := []batchedits.BatchEdit{{Op: "edit", Path: "src/code"}}
	if err := x.exportCandidate(runner.TurnResult{Edits: edits}); err != nil || len(roundObject(x.attempt["turn"])["deliverables"].([]any)) != 1 {
		t.Fatalf("valid resolution %v", err)
	}
	x.Reverify = true
	x.ops.verify = func(string, string, string) worktree.VerifyResult {
		return worktree.VerifyResult{ExitCode: 1, Reason: "FAILED", MatchedRepoPaths: []string{"src/code"}}
	}
	if err := x.verifyCandidate(runner.TurnResult{OK: true, WorkerState: workerString("completed")}); err != nil || x.attempt["reason"] != "FAILED" || x.attempt["ok"] != false {
		t.Fatalf("failed verification lost %v %v", err, x.attempt)
	}
	roundObject(x.attempt["verify"])["matched_repo_paths"].([]any)[0] = "drift"
	if roundObject(x.attempt["local_verify"])["matched_repo_paths"].([]any)[0] != "src/code" {
		t.Fatal("shared paths in local verification")
	}
	roundObject(x.attempt["verify"])["reason"] = "merged"
	if roundObject(x.attempt["local_verify"])["reason"] != "FAILED" {
		t.Fatal("local result overwritten")
	}
	original := maps.Clone(x.attempt)
	x.attempt["lease_id"] = "stale"
	roundFailure(t, x.exportCandidate(runner.TurnResult{}), "LEASE_MISMATCH")
	x.attempt = original
}
func TestOCCRoundExecStorageFailures(t *testing.T) {
	x := roundTestExecution(t)
	if err := os.Symlink(x.State.Common, x.State.Root+"-alias"); err != nil {
		t.Fatal(err)
	}
	x.State.Root += "-alias"
	if err := x.transaction(func() error { return nil }); err == nil {
		t.Fatal("invalid lock path")
	}
	x = roundTestExecution(t)
	x.item["pending_rebase"] = map[string]any{"target_tip": "base2"}
	if err := x.start(); err == nil {
		t.Fatal("pending rebase ignored")
	}
	x = roundTestExecution(t)
	x.run["bad"] = make(chan int)
	if err := x.start(); err == nil {
		t.Fatal("stored invalid snapshot")
	}
	x = roundTestExecution(t)
	x.ops.verify = func(string, string, string) worktree.VerifyResult {
		x.RunID = "gone"
		return worktree.VerifyResult{OK: true}
	}
	if _, err := x.execute(); err == nil {
		t.Fatal("failed to observe run change before final save")
	}
}

func TestOCCRoundExecUnknownPool(t *testing.T) {
	x := roundTestExecution(t)
	x.Repo = frozenEditRepo(t)
	x.run["child_wt"] = x.Repo
	x.run["base_sha"] = "HEAD"
	x.item["head_sha"] = "HEAD"
	x.item["base_sha"] = "HEAD"
	delete(roundObject(x.item["spec"]), "edits")
	roundSaveFixture(t, x)
	called := false
	x.workerTurn = func(req runner.TurnRequest) (runner.TurnResult, error) {
		called = true
		return runner.TurnResult{PoolExited: true, PoolInstanceID: workerString("lost"), StartUnknown: true}, nil
	}
	x.ops.poolLost = func(_ *State, pool, origin string) error {
		if pool != "lost" || origin == "" {
			t.Fatalf("lost pool %s %s", pool, origin)
		}
		return os.ErrClosed
	}
	if _, err := x.execute(); !errors.Is(err, os.ErrClosed) || !called {
		t.Fatalf("lost pool callback: %v %v %v", called, err, x.attempt)
	}
	x = roundTestExecution(t)
	if _, err := x.begin(); err != nil {
		t.Fatal(err)
	}
	x.attempt["turn"] = map[string]any{"stop_unconfirmed": true}
	x.attempt["state"] = "finished"
	if err := x.save(true, nil); err != nil {
		t.Fatal(err)
	}
	if _, ok := x.attempt["ended_at"]; ok {
		t.Fatal("unknown stop marked finished")
	}
	if _, ok := x.attempt["owner_pid"]; ok {
		t.Fatal("stale owner")
	}
}
