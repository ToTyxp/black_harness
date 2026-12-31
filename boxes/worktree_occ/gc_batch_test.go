package worktree_occ

import (
	"testing"

	"bbx-go/vocab"
)

func TestGCBatchContract(t *testing.T) {
	var sample struct {
		Cases []struct {
			Item   map[string]any
			Stable bool
		}
	}
	readGCFixture(t, "occgcbatch", &sample)
	if len(sample.Cases) == 0 {
		t.Fatal("missing stability cases")
	}
	for _, tc := range sample.Cases {
		ok, err := gcStable(tc.Item)
		if err != nil || ok != tc.Stable {
			t.Fatalf("%v got %t %v", tc.Item, ok, err)
		}
	}
}

func TestGCStoppedEvidence(t *testing.T) {
	for _, value := range []any{false, 0, 0.0, "", nil, []any{}, map[string]any{}} {
		if gcStopped("ABORTED", map[string]any{"ended_at": value}) {
			t.Errorf("accepted missing end evidence %v", value)
		}
	}
	if !gcStopped("ABORTED", map[string]any{"ended_at": 1.25}) {
		t.Fatal("lost timestamp")
	}
	item := map[string]any{"ready": true, "pending_stage": map[string]any{}, "pending_recast": map[string]any{}}
	if ok, err := gcStable(item); !ok || err != nil {
		t.Fatalf("empty pending record treated as active: %t, %v", ok, err)
	}
}

func TestGCBatchOwnership(t *testing.T) {
	run := gcRun("run", "inst", vocab.MainRef)
	one := map[string]any{"slice_id": "one", "rounds": []any{}, "ready": true, "head_sha": "start", "staged_oid": "tip"}
	run["slices"] = map[string]any{"one": one}
	if ok, err := gcBatchStable(run, true); !ok || err != nil {
		t.Fatalf("ready run: %v %v", ok, err)
	}
	owners := map[string]gcRefOwner{}
	if !gcBatchRefs(run, nil, true, owners) || !owners[PreparedRef(run)].disposed {
		t.Fatal(owners)
	}
	merge := map[string]any{"run_ids": []any{"run"}}
	if gcBatchRefs(run, merge, true, owners) || owners[ImportedRef("run", "one")].disposed {
		t.Fatal("missing disposition")
	}
	run["landed"] = map[string]any{"slice_heads": map[string]any{"one": "tip"}}
	if !gcBatchRefs(run, merge, true, owners) || !owners[StagedRef("run", "one")].disposed {
		t.Fatal(owners)
	}
	for _, value := range []string{"engine_landed", "coordinator_resolved", "unresolved"} {
		merge["slice_dispositions"] = map[string]any{"run": map[string]any{"one": value}}
		if gcBatchRefs(run, merge, true, owners) != (value != "unresolved") {
			t.Fatal(value, owners)
		}
	}
	if ok, err := gcBatchStable(run, false); ok || err != nil {
		t.Fatal("active run cleared")
	}
	for _, key := range []string{"pending_stage", "pending_rebase", "pending_recast"} {
		one[key] = map[string]any{"state": "waiting"}
		if ok, err := gcBatchStable(run, true); ok || err != nil {
			t.Fatal(key, ok, err)
		}
		delete(one, key)
	}
	one["slice_id"] = "mismatch"
	if _, err := gcBatchStable(run, true); err == nil {
		t.Fatal("failed to reject a mismatched slice ID")
	}
}
