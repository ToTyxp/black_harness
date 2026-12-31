package worktree_occ

import (
	"encoding/json"
	"math"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestOCCWaitReceiptContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occwaitreceipt.json")
	stateMust(t, err)
	for _, raw := range f["cases"].([]any) {
		row := rowMap(raw)
		var lease worktree.ScopeLease
		stateMust(t, DecodeRecord(rowMap(row["lease"]), &lease))
		summary, err := WaitReceipt(rowMap(f["run"]), lease)
		stateMust(t, err)
		got, err := json.Marshal(summary)
		stateMust(t, err)
		want, err := json.Marshal(row["expected"])
		stateMust(t, err)
		if string(got) != string(want) {
			t.Fatalf("receipt %s want %s", got, want)
		}
	}
}

func TestOCCWaitHandoff(t *testing.T) {
	lease := worktree.ScopeLease{State: worktree.LeaseAbsorbed, LeaseID: "l", SliceID: "s"}
	_, err := WaitReceipt(nil, lease)
	stateRequireCode(t, err, "SLICE_NOT_FOUND")
	attempt := map[string]any{"lease_id": "different", "turn": map[string]any{"summary": "other"}}
	run := map[string]any{"slices": map[string]any{"s": map[string]any{"rounds": []any{attempt}}}}
	_, err = WaitReceipt(run, lease)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	run["partial_landed"] = map[string]any{"slice_heads": map[string]any{"s": "base"}}
	summary, err := WaitReceipt(run, lease)
	stateMust(t, err)
	if summary["summary"] != nil || summary["landed_oid"] != "base" {
		t.Fatal(summary)
	}
	attempt["lease_id"] = "l"
	summary, err = WaitReceipt(run, lease)
	stateMust(t, err)
	if !reflect.DeepEqual(summary["group_lease_ids"], []any{"l"}) || summary["group_landed_oid"] != "base" {
		t.Fatal(summary)
	}
	attempt["group_lease_ids"] = []string{"x", "l"}
	attempt["group_landed_oid"] = "committed"
	summary, err = WaitReceipt(run, lease)
	stateMust(t, err)
	if !reflect.DeepEqual(summary["group_lease_ids"], []any{"x", "l"}) || summary["group_landed_oid"] != "committed" {
		t.Fatal(summary)
	}
	lease.State = worktree.LeaseEscalated
	attempt["failure_attribution"] = map[string]any{"tree_oid": "pinned"}
	summary, err = WaitReceipt(run, lease)
	stateMust(t, err)
	if rowMap(summary["failure_attribution"])["tree_oid"] != "pinned" {
		t.Fatal(summary)
	}
	lease.CreatedTS = math.NaN()
	if _, err := WaitReceipt(run, lease); err == nil {
		t.Fatal("accepted non-finite timestamp")
	}
}
