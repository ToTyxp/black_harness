package worktree_occ

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"strconv"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCAdmissionContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_admission.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 2 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing admission cases")
	}
	for _, raw := range cases {
		tc := raw.(map[string]any)
		item := map[string]any{"rounds": []any{map[string]any{"state": tc["state"], "owner_pid": os.Getpid()}}, "slice_id": "busy"}
		err := RequireIdle(item)
		var e *vocab.BbxError
		if tc["busy"] == true {
			if !errors.As(err, &e) || e.Phase != "lock" || e.Code != tc["code"] || e.Message != "busy" {
				t.Fatalf("busy owner accepted: %v", err)
			}
		} else if err != nil {
			t.Fatal(err)
		}
	}
	run := map[string]any{"target_ref": "refs/heads/branch", "branch_contract": map[string]any{"max_parallel": nil}}
	if over, err := ParallelLimitReached(nil, run, 1); err != nil || over {
		t.Fatalf("unbounded: %t %v", over, err)
	}
	state := NewState(t.TempDir(), t.TempDir())
	run["branch_contract"] = map[string]any{"max_parallel": 1}
	if over, err := ParallelLimitReached(state, run, 2); err != nil || !over {
		t.Fatalf("bounded: %t %v", over, err)
	}
	leases := []worktree.ScopeLease{{State: "ACTIVE"}, {State: "UNKNOWN"}, {State: "ABSORBED"}, {State: "ESCALATED"}}
	if !parallelSlotsExceeded(leases, vocab.IntegerOf(2), 1) || parallelSlotsExceeded(leases, vocab.IntegerOf(3), 1) {
		t.Fatal("wrong active or unknown slot accounting")
	}
	run["branch_contract"] = map[string]any{"max_parallel": json.Number("9223372036854775808")}
	if over, err := ParallelLimitReached(state, run, 1); err != nil || over {
		t.Fatalf("large limit refused: %v %v", over, err)
	}
	run["branch_contract"] = map[string]any{"max_parallel": "not an integer"}
	_, err = ParallelLimitReached(state, run, 1)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestOCCWideAdmissionCountsUncertainWorkers(t *testing.T) {
	state := NewState(t.TempDir(), t.TempDir())
	items := map[string]any{}
	run := map[string]any{"run_id": "workers", "target_ref": "refs/heads/feat/working", "instance_id": "i", "slices": items}
	for _, id := range []string{"active", "unknown"} {
		item := map[string]any{"slice_id": id, "generation": 1, "spec": map[string]any{"scope": map[string]any{"allowed": []any{id}}}}
		lease := NewLease(run, item, "request", id, nil)
		if id == "unknown" {
			Transition(lease, "UNKNOWN", "", nil)
		}
		items[id] = item
	}
	stateMust(t, state.SaveRun(run))
	// One above MaxInt still admits MaxInt-1 new slots; it does not admit
	// MaxInt when both an active and an uncertain worker hold a reservation.
	run["branch_contract"] = map[string]any{"max_parallel": json.Number(strconv.FormatUint(uint64(math.MaxInt)+1, 10))}
	for count, want := range map[int]bool{math.MaxInt - 1: false, math.MaxInt: true} {
		over, err := ParallelLimitReached(state, run, count)
		if err != nil || over != want {
			t.Fatalf("requested %d, over=%v err=%v", count, over, err)
		}
	}
}
