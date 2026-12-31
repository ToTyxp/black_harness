package worktree_occ

import (
	"errors"
	"maps"
	"testing"

	"bbx-go/contracts/ports/runner"
)

func TestOCCNeverDispatched(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occdispatched.json")
	leaseOK(t, err)
	rows := leaseList(fixture["cases"])
	if len(rows) != 10 {
		t.Fatal("missing dispatch fixtures")
	}
	for _, raw := range rows {
		c := leaseObject(raw)
		if got := neverDispatched(leaseObject(c["run"]), leaseObject(c["item"]), leaseObject(c["row"])); got != c["never"] {
			t.Fatal(c["mode"], got)
		}
	}
	if neverDispatched(nil, nil, nil) {
		t.Fatal("unbound reservation released")
	}
}

func stopInput() (map[string]any, map[string]any) {
	row := map[string]any{"request_id": "R", "instance_id": "I", "run_id": "run", "slice_id": "one", "pool_instance_id": nil, "thread_id": nil, "turn_id": nil, "lease_id": "L", "generation": 1, "attempt_id": "A", "job_pid": 0}
	attempt := map[string]any{"lease_id": "L", "generation": 1, "dispatch_kind": "worker", "budget": map[string]any{"attempt_id": "A"}, "attempt_states": map[string]any{"A": "authorized"}, "runner_authority": "runner"}
	return row, attempt
}

func TestOCCUnstarted(t *testing.T) {
	row, attempt := stopInput()
	binding, prior, err := stopBinding(row, attempt)
	leaseOK(t, err)
	if binding["runner_authority"] != "runner" || binding["host_exited"] != false || binding["attempt_id"] != "A" || len(prior) != 0 {
		t.Fatal(binding, prior)
	}
	id, err := unstartedIdentity(attempt, row)
	leaseOK(t, err)
	if id == nil || *id != (runner.AttemptIdentity{RequestID: "R", AttemptID: "A", LeaseID: "L", Generation: 1}) {
		t.Fatal(id)
	}
	item := map[string]any{"rounds": []any{attempt}, "attempts_used": 1}
	attempt["attempt_no"] = 1
	attempt["context_attempt_states"] = map[string]any{}
	pool := "P"
	proof := runner.StopConfirmation{Confirmed: true, Reason: "not_started", Unstarted: id, PoolInstanceID: &pool}
	if settled, err := settleUnstarted(item, row, runner.StopConfirmation{}); settled || err != nil {
		t.Fatal(settled, err)
	}
	if settled, err := settleUnstarted(item, row, proof); !settled || err != nil {
		t.Fatal(settled, err)
	}
	if AllAttemptStates(attempt)["A"] != "unused" {
		t.Fatal(attempt)
	}
	if identity, err := unstartedIdentity(attempt, row); err != nil || identity != nil {
		t.Fatal("duplicate refund", identity, err)
	}
	if binding, prior, err := stopBinding(row, nil); err != nil || len(prior) != 0 || binding["attempt_id"] != "A" {
		t.Fatal(binding, prior, err)
	}
}

func TestOCCPriorBindings(t *testing.T) {
	row, attempt := stopInput()
	row["pool_instance_id"] = "P"
	row["thread_id"] = "T"
	attempt["attempt_states"] = map[string]any{"A": "started", "A:2": "authorized"}
	attempt["prior_turn_ids"] = map[string]any{"A": "turn-a"}
	binding, prior, err := stopBinding(row, attempt)
	leaseOK(t, err)
	if binding["attempt_id"] != "A:2" || binding["thread_id"] != nil || binding["pool_instance_id"] != nil || len(prior) != 1 || prior[0].turn != "turn-a" {
		t.Fatal(binding, prior)
	}
	leaseObject(attempt["attempt_states"])["A"] = "authorized"
	if id, err := unstartedIdentity(attempt, row); err != nil || id != nil {
		t.Fatal(id, err)
	}
	attempt["context_rounds"] = 1
	attempt["context_attempt_states"] = map[string]any{"wrong": "unused"}
	if _, _, err := stopBinding(row, attempt); err == nil {
		t.Fatal("context identity mismatch")
	}
}

func TestOCCMissingAuth(t *testing.T) {
	row, attempt := stopInput()
	if got, err := unstartedIdentity(nil, row); err != nil || got != nil {
		t.Fatal(got, err)
	}
	row["attempt_id"] = ""
	attempt["budget"] = map[string]any{"attempt_id": ""}
	if _, err := unstartedIdentity(attempt, row); err == nil {
		t.Fatal("missing authorization accepted")
	}
	if _, _, err := stopBinding(row, attempt); err == nil {
		t.Fatal("missing binding accepted")
	}
}

func TestOCCStopProof(t *testing.T) {
	row, _ := stopInput()
	pool, thread, turn, first := "pool", "thread", "turn", "first"
	row["pool_instance_id"], row["thread_id"], row["turn_id"] = pool, thread, turn
	prior := []priorAuthorization{{"prev", first}}
	proof := runner.StopConfirmation{Confirmed: true, Reason: "stopped", PoolInstanceID: &pool, ThreadID: &thread, TurnID: &turn}
	confirm := func(record map[string]any) (runner.StopConfirmation, error) {
		p := proof
		if record["attempt_id"] == "prev" {
			if record["turn_id"] != "first" {
				t.Fatal(record)
			}
			p.TurnID = &first
		}
		return p, nil
	}
	binding := LeaseBinding(row)
	if got := stopProof(confirm, row, binding, prior); got == nil || !got.Confirmed {
		t.Fatal("lost proof")
	}
	if stopProof(nil, row, binding, prior) != nil {
		t.Fatal("accepted missing callback")
	}
	if stopProof(func(map[string]any) (runner.StopConfirmation, error) { return proof, errors.New("offline") }, row, binding, prior) != nil {
		t.Fatal("accepted failed callback")
	}
	if stopProof(func(map[string]any) (runner.StopConfirmation, error) { return proof, nil }, row, binding, prior) != nil {
		t.Fatal("accepted wrong previous turn")
	}
	for _, field := range []string{"thread_id", "turn_id", "pool_instance_id"} {
		bad := maps.Clone(row)
		bad[field] = "other"
		if stopProof(confirm, bad, binding, prior) != nil {
			t.Fatal("ignored mismatch", field)
		}
	}
	if validStop(proof, row, binding, []priorAuthorization{{"prev", "turn"}}) {
		t.Fatal("accepted duplicate turn")
	}
	proof.Confirmed = false
	if validStop(proof, row, binding, nil) {
		t.Fatal("accepted unconfirmed")
	}
	proof.Confirmed = true
	proof.Reason = "not_started"
	proof.PoolInstanceID = nil
	binding["pool_instance_id"] = nil
	if !validStop(proof, row, binding, nil) {
		t.Fatal("ignored link-scoped authorization")
	}
}
