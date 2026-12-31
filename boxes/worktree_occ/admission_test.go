package worktree_occ

import (
	"errors"
	"os"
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
	if !parallelSlotsExceeded(leases, 2, 1) || parallelSlotsExceeded(leases, 3, 1) {
		t.Fatal("wrong active or unknown slot accounting")
	}
}
