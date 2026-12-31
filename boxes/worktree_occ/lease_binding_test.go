package worktree_occ

import (
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/runner"
)

func dispatchExample(t *testing.T) (*WorktreeOccEngine, string, *State, map[string]any) {
	t.Helper()
	root, git := delegationRepo(t)
	git("branch", "feat/topic")
	e := &WorktreeOccEngine{ConfigDir: t.TempDir()}
	_, s, err := e.repository(root)
	leaseOK(t, err)
	attempt := map[string]any{"state": "started", "lease_id": "L", "generation": 1, "owner_pid": os.Getpid(), "budget": map[string]any{"attempt_id": "A"}, "attempt_states": map[string]any{"A": "authorized"}}
	item := map[string]any{"slice_id": "one", "generation": 1, "rounds": []any{attempt}, "spec": map[string]any{"scope": map[string]any{"allowed": []string{"a"}}}}
	run := map[string]any{"run_id": "run", "instance_id": "I", "target_ref": "refs/heads/feat/topic", "slices": map[string]any{"one": item}}
	row := NewLease(run, item, "R", "A", nil)
	row["lease_id"] = "L"
	leaseOK(t, s.SaveRun(run))
	return e, root, s, run
}

func TestOCCBindLease(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occbind.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 4 {
		t.Fatal("missing bind fixtures")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		row := leaseObject(c["before"])
		err := Bind(row, leaseText(c["pool"]), leaseText(c["thread"]), leaseText(c["turn"]))
		if code := leaseText(c["error"]); code != "" {
			leaseCode(t, err, code)
		} else {
			leaseOK(t, err)
		}
		if !reflect.DeepEqual(row, c["after"]) {
			t.Fatal(row, c)
		}
	}
	e, repo, s, run := dispatchExample(t)
	leaseID, thread, turn, generation := "L", "thread", "turn", 1
	request := runner.TurnRequest{Repo: repo, LeaseID: &leaseID, Generation: &generation, Budget: &runner.BudgetEnvelope{AttemptID: "A"}}
	got, err := e.WorkerRequestID(request)
	if err != nil || got != "R" {
		t.Fatalf("worker request %q %#v", got, err)
	}
	binding := runner.PoolBinding{PoolInstanceID: "pool", ThreadID: &thread, TurnID: &turn, LeaseID: "L", Generation: 1}
	leaseOK(t, e.BindLease(repo, binding, "A"))
	open, err := e.OpenLeases(repo, "topic")
	if err != nil || len(open) != 1 || *open[0].ThreadID != thread || *open[0].TurnID != turn {
		t.Fatal(open, err)
	}
	binding.PoolInstanceID = "other"
	leaseCode(t, e.BindLease(repo, binding, "A"), "POOL_BINDING_MISMATCH")
	binding.PoolInstanceID = "pool"
	item := leaseObject(leaseObject(run["slices"])["one"])
	row := leaseObject(item["lease"])
	row["state"] = "UNKNOWN"
	leaseOK(t, s.SaveRun(run))
	leaseOK(t, e.BindLease(repo, binding, "A"))
	_, err = e.WorkerRequestID(request)
	leaseCode(t, err, "LEASE_MISMATCH")
	binding.ThreadID = nil
	leaseCode(t, e.BindLease(repo, binding, "A"), "LEASE_MISMATCH")
	leaseCode(t, e.BindLease(repo, binding, "different"), "LEASE_MISMATCH")
	row["state"] = "ACTIVE"
	row["unexpected"] = true
	leaseOK(t, s.SaveRun(run))
	if err := e.BindLease(repo, binding, "A"); err == nil {
		t.Fatal("malformed row accepted")
	}
}

func TestOCCBindFailures(t *testing.T) {
	e, repo, s, run := dispatchExample(t)
	if _, err := e.OpenLeases(repo+"/missing", "topic"); err == nil {
		t.Fatal("invalid repo")
	}
	if _, err := e.OpenLeases(repo, "../bad"); err == nil {
		t.Fatal("invalid branch")
	}
	if _, err := e.WorkerRequestID(runner.TurnRequest{Repo: repo + "/missing"}); err == nil {
		t.Fatal("missing repo")
	}
	leaseCode(t, e.BindLease(repo, runner.PoolBinding{}, ""), "LEASE_NOT_FOUND")
	unlock, err := s.Locks().SliceLock("run", "one", false)
	leaseOK(t, err)
	leaseCode(t, e.BindLease(repo, runner.PoolBinding{LeaseID: "L"}, ""), "SLICE_LOCK_BUSY")
	unlock()
	item := leaseObject(leaseObject(run["slices"])["one"])
	item["generation"] = 2
	leaseOK(t, s.SaveRun(run))
	leaseCode(t, e.BindLease(repo, runner.PoolBinding{LeaseID: "L"}, ""), "LEASE_MISMATCH")
}

func TestOCCAuthorizationChecks(t *testing.T) {
	attempt := map[string]any{"attempt_states": map[string]any{"A": "authorized"}, "budget": map[string]any{"attempt_id": "A"}, "context_rounds": 1, "prior_turn_ids": map[string]any{"prev": "old"}}
	turn := "old"
	if authorizedBinding(attempt, "", nil) || authorizedBinding(attempt, "A", &turn) || latestAuthorization(nil, "A") {
		t.Fatal("stale authorization")
	}
	delete(attempt, "context_rounds")
	if authorizedBinding(attempt, "A", &turn) {
		t.Fatal("accepted prior turn")
	}
	if !authorizedBinding(nil, "", nil) {
		t.Fatal("unversioned ordinary acknowledgement rejected")
	}
}

func TestOCCContinuationSession(t *testing.T) {
	pool, thread, empty := "pool", "thread", ""
	id := ContextID("A", 1)
	gen := 1
	request := runner.TurnRequest{Generation: &gen, Budget: &runner.BudgetEnvelope{AttemptID: id}, ExpectedPoolInstanceID: &pool}
	row := map[string]any{"attempt_id": "A", "state": "ACTIVE", "generation": gen, "pool_instance_id": pool, "thread_id": nil}
	attempt := map[string]any{"owner_pid": os.Getpid(), "attempt_states": map[string]any{"A": "started"}, "context_rounds": 1, "context_attempt_states": map[string]any{id: "authorized"}, "budget": map[string]any{"attempt_id": "A"}}
	if !canDispatchWorker(request, row, attempt) {
		t.Fatal("nil session must match nil")
	}
	request.SessionID = &empty
	if canDispatchWorker(request, row, attempt) {
		t.Fatal("empty string matched absent thread")
	}
	request.SessionID = &thread
	row["thread_id"] = thread
	if !canDispatchWorker(request, row, attempt) {
		t.Fatal("same thread rejected")
	}
}
