package worktree_occ

import (
	"maps"
	"math"
	"os"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func roundLeaseInput(t *testing.T) (RoundRequest, map[string]any, map[string]any, map[string]any, worktree.BranchInstanceSnapshot) {
	t.Helper()
	state := NewState(t.TempDir(), t.TempDir())
	request := RoundRequest{State: state, RunID: "R", SID: "S", MaxAttempts: vocab.IntegerOf(2)}
	spec := map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}}
	item := map[string]any{"slice_id": "S", "generation": 2, "attempts_used": 0, "spec": spec, "rounds": []any{}}
	run := map[string]any{"run_id": "R", "instance_id": "I", "contract_version": 1, "target_ref": "refs/heads/topic", "branch_contract": map[string]any{}, "slices": map[string]any{"S": item}}
	attempt := map[string]any{"state": "started", "round_id": "r1", "owner_pid": os.Getpid(), "spec": spec}
	return request, run, item, attempt, worktree.BranchInstanceSnapshot{ContractVersion: 1}
}

func TestOCCRoundLeaseContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_round_lease.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 1 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing lease fixture")
	}
	for _, raw := range cases {
		tc := roundObject(raw)
		session := ResumableTurnSessionID(roundObject(tc["attempt"]))
		if budgetValue(session) != tc["session"] {
			t.Fatal("lost session")
		}
		req, run, item, attempt, snapshot := roundLeaseInput(t)
		if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err != nil {
			t.Fatal(err)
		}
		if roundObject(item["lease"])["attempt_id"] != "I:R:S:2:1" || attempt["lease_id"] != roundObject(item["lease"])["lease_id"] || attempt["generation"] != 2 {
			t.Fatalf("authorization %+v", attempt)
		}
		lease := roundObject(item["lease"])
		lease["pool_instance_id"] = "pool"
		lease["thread_id"] = *session
		lease["turn_id"] = "turn1"
		first := maps.Clone(attempt)
		first["attempt_states"] = map[string]any{"I:R:S:2:1": "started"}
		attempt["attempt_states"] = maps.Clone(roundObject(first["attempt_states"]))
		attempt["context_attempt_states"] = map[string]any{"I:R:S:2:1:ctx1": "authorized"}
		prior := runner.TurnResult{SessionID: session, PoolInstanceID: workerString("pool"), TurnID: workerString("bad")}
		_, err = saveRoundLease(run, item, first, attempt, false, &prior)
		roundFailure(t, err, "POOL_BINDING_MISMATCH")
		if lease["turn_id"] != "turn1" {
			t.Fatal("mismatch cleared binding")
		}
		prior.TurnID = workerString("turn1")
		row, err := saveRoundLease(run, item, first, attempt, false, &prior)
		if err != nil || row["turn_id"] != nil || roundObject(attempt["prior_turn_ids"])["I:R:S:2:1"] != "turn1" {
			t.Fatalf("handoff: %+v %v", row, err)
		}
		first["budget"] = map[string]any{"attempt_id": ""}
		if _, err = saveRoundLease(run, item, first, attempt, false, nil); err == nil {
			t.Fatal("invalid authorization chain")
		}
		attempt["turn"] = map[string]any{"pool_exited": true, "pool_instance_id": "lost"}
		_, err = saveRoundLease(run, item, first, attempt, true, nil)
		roundFailure(t, err, "LEASE_MISMATCH")
		if row, err := saveRoundLease(run, item, nil, nil, false, nil); row != nil || err != nil {
			t.Fatal("missing lease")
		}
		attempt["turn"] = map[string]any{"pool_instance_id": "different"}
		_, err = saveRoundLease(run, item, attempt, attempt, true, nil)
		roundFailure(t, err, "POOL_BINDING_MISMATCH")
		attempt["turn"] = map[string]any{"ok": false, "reason": "interrupted"}
		_, err = saveRoundLease(run, item, attempt, attempt, true, nil)
		if err != nil {
			t.Fatal(err)
		}
	}
}

func TestRoundLeaseReservation(t *testing.T) {
	req, run, item, attempt, snapshot := roundLeaseInput(t)
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err != nil {
		t.Fatal(err)
	}
	req.LeaseID = roundOption(attempt["lease_id"])
	item["preflight_reserved"] = true
	item["reservation"] = attempt["budget"]
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err != nil || attempt["preflight_reserved"] != true {
		t.Fatalf("submitted %v %+v", err, attempt)
	}
	req.MaxAttempts = vocab.IntegerOf(1)
	roundFailure(t, authorizeRound(req, run, item, attempt, 0, nil, snapshot), "LEASE_MISMATCH")
	snapshot.ContractVersion++
	roundFailure(t, authorizeRound(req, run, item, attempt, 0, nil, snapshot), "BRANCH_CONTRACT_CHANGED")
	req.LeaseID = workerString("bad")
	roundFailure(t, authorizeRound(req, run, item, attempt, 0, nil, snapshot), "LEASE_MISMATCH")
	req.Effort = workerString("invalid")
	roundFailure(t, authorizeRound(req, run, item, attempt, 0, nil, snapshot), "INVALID_EFFORT")
	req.Effort = nil
	roundObject(run["branch_contract"])["max_attempts"] = 1
	roundFailure(t, authorizeRound(req, run, item, attempt, 0, nil, snapshot), "BRANCH_BUDGET_CHANGED")
}

func TestRoundReverifyReservation(t *testing.T) {
	req, run, item, attempt, snapshot := roundLeaseInput(t)
	req.Reverify = true
	item["recovery"] = map[string]any{"state": "ESCALATED", "generation": 1, "lease_id": "prior", "read_pins": []any{map[string]any{"path": "doc", "blob_oid": "abc"}}}
	if err := authorizeRound(req, run, item, attempt, 3, nil, snapshot); err != nil || roundObject(item["lease"])["attempt_id"] != "R:S:4" || attempt["budget"] != nil {
		t.Fatalf("reverify %+v %v", attempt, err)
	}
	req, run, item, attempt, snapshot = roundLeaseInput(t)
	req.Reverify = true
	item["recovery"] = map[string]any{"read_pins": "invalid"}
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err == nil {
		t.Fatal("malformed pins")
	}
	scope := roundObject(roundObject(item["spec"])["scope"])
	scope["allowed"] = true
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err == nil {
		t.Fatal("malformed scope")
	}
	scope["allowed"] = []any{"../bad"}
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err == nil {
		t.Fatal("invalid allowed path")
	}
}

func TestRoundAdmissionErrors(t *testing.T) {
	req, run, item, attempt, snapshot := roundLeaseInput(t)
	deadline := math.Inf(1)
	snapshot.Contract.DeadlineTS = &deadline
	roundObject(run["branch_contract"])["deadline_ts"] = deadline
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err == nil {
		t.Fatal("accepted infinite stored budget")
	}
	req, run, item, attempt, snapshot = roundLeaseInput(t)
	limit := vocab.IntegerOf(1)
	snapshot.Contract.MaxParallel = &limit
	roundObject(run["branch_contract"])["max_parallel"] = jsonstrict.WireInteger(limit)
	if err := os.Symlink(req.State.Common, req.State.Root); err != nil {
		t.Fatal(err)
	}
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err == nil {
		t.Fatal("invalid state root accepted")
	}
}

func TestRoundParallelSlots(t *testing.T) {
	req, run, item, attempt, snapshot := roundLeaseInput(t)
	if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err != nil {
		t.Fatal(err)
	}
	if _, err := SaveRun(req.State, run); err != nil {
		t.Fatal(err)
	}
	limit := vocab.IntegerOf(1)
	snapshot.Contract.MaxParallel = &limit
	roundObject(run["branch_contract"])["max_parallel"] = jsonstrict.WireInteger(limit)
	second := map[string]any{"spec": item["spec"]}
	if err := authorizeRound(req, run, item, second, 1, nil, snapshot); err != nil || second["reason"] != "BUDGET_PARALLEL_EXCEEDED" || second["lease_id"] != nil {
		t.Fatalf("parallel admission %+v %v", second, err)
	}
	item["pending_rebase"] = map[string]any{"target": "x"}
	roundFailure(t, authorizeRound(req, run, item, second, 1, nil, snapshot), "BUDGET_PARALLEL_EXCEEDED")
	item["pending_f3_rebase"] = map[string]any{"old_staged_oid": "x"}
	roundFailure(t, authorizeRound(req, run, item, second, 1, nil, snapshot), "REBASE_INTERRUPTED")
}

func TestRoundInterrupted(t *testing.T) {
	for _, started := range []bool{true, false} {
		req, run, item, attempt, snapshot := roundLeaseInput(t)
		if err := releaseInterrupted(req.State, "missing", req.SID, attempt); err == nil {
			t.Fatal("missing run")
		}
		if err := authorizeRound(req, run, item, attempt, 0, nil, snapshot); err != nil {
			t.Fatal(err)
		}
		if started {
			roundObject(attempt["attempt_states"])["I:R:S:2:1"] = "authorized"
		}
		item["rounds"] = []any{attempt}
		if _, err := SaveRun(req.State, run); err != nil {
			t.Fatal(err)
		}
		if err := releaseInterrupted(req.State, "R", "S", map[string]any{"round_id": "other"}); err != nil {
			t.Fatal(err)
		}
		if err := releaseInterrupted(req.State, "R", "S", attempt); err != nil {
			t.Fatal(err)
		}
		saved, err := req.State.Run("R", true)
		if err != nil {
			t.Fatal(err)
		}
		current := roundObject(roundObject(saved["slices"])["S"])
		if Latest(current)["owner_pid"] != nil {
			t.Fatal("host still marked active")
		}
		if started && roundObject(current["lease"])["state"] != "UNKNOWN" || !started && current["lease"] != nil {
			t.Fatalf("after interrupt: %+v", current)
		}
	}
}
