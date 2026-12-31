package worktree_occ

import (
	"reflect"
	"slices"
	"testing"
)

func TestOCCSliceStateContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occslicestate.json")
	stateMust(t, err)
	run := rowMap(f["run"])
	for _, raw := range f["cases"].([]any) {
		row := rowMap(raw)
		item := rowMap(row["item"])
		want := row["missing"].([]any)
		got := MissingSpec(run, item)
		if len(want) != len(got) {
			t.Fatalf("missing %v want %v", got, want)
		}
		for i, key := range got {
			if key != want[i] {
				t.Errorf("missing %v want %v", got, want)
			}
		}
		if !reflect.DeepEqual(Latest(item), row["latest"]) || !reflect.DeepEqual(StagedRound(item), row["staged"]) || SliceBase(run, item) != row["base"] {
			t.Fatalf("wrong round or base for %v", item)
		}
	}
}

func TestOCCSliceReadiness(t *testing.T) {
	item := map[string]any{"slice_id": "s"}
	_, err := ItemFor(nil, "s")
	stateRequireCode(t, err, "SLICE_NOT_FOUND")
	run := map[string]any{"run_id": "r", "slices": map[string]any{"s": item}}
	_, err = ItemFor(run, "s")
	stateRequireCode(t, err, "SLICE_NOT_READY")
	item["ready"] = true
	got, err := ItemFor(run, "s")
	stateMust(t, err)
	if got["slice_id"] != "s" || Latest(item) != nil || StagedRound(item) != nil {
		t.Fatal(got)
	}
	run["manifest"] = map[string]any{"s": map[string]any{"edits": []any{}}}
	if !EditsStripped(run, item) {
		t.Fatal("manifest edits lost")
	}
	item["rounds"] = []any{map[string]any{"spec": map[string]any{"edits": []any{}}}}
	if !EditsStripped(nil, item) {
		t.Fatal("round edits lost")
	}
	item["spec"] = map[string]any{"edits": []any{}, "goal": "ok"}
	if !slices.Equal(MissingSpec(run, item), []string{"verify_cmd", "scope"}) {
		t.Fatal(item)
	}
}

func TestOCCSliceOpening(t *testing.T) {
	journal := map[string]any{"old_staged_oid": "x"}
	for _, tc := range []struct {
		run, item map[string]any
		code      string
	}{
		{map[string]any{"landed": true}, nil, "RUN_CLOSED"},
		{map[string]any{"landed": true, "pending_landing": journal, "pending_f3_landing": journal}, nil, "RUN_CLOSED"},
		{map[string]any{"merged_verified_sha": "oid"}, nil, "RUN_CLOSED"},
		{map[string]any{"pending_landing": journal}, nil, "RUN_CLOSED"},
		{map[string]any{"pending_landing": journal, "pending_f3_landing": journal}, nil, "BAD_STATE_RECORD"},
		{map[string]any{"partial_landed": map[string]any{"slice_heads": map[string]any{"s": "x"}}}, map[string]any{"slice_id": "s"}, "SLICE_ALREADY_LANDED"},
		{nil, map[string]any{"staged_oid": "x"}, "SLICE_ALREADY_STAGED"},
		{nil, map[string]any{"pending_stage": journal}, "SLICE_ALREADY_STAGED"},
		{nil, map[string]any{"pending_recast": journal}, "RECAST_INTERRUPTED"},
		{nil, map[string]any{"pending_rebase": journal}, "REBASE_INTERRUPTED"},
		{nil, map[string]any{"pending_rebase": map[string]any{"target": "base"}}, "REBASE_INTERRUPTED"},
		{nil, map[string]any{"pending_f3_rebase": map[string]any{}}, "REBASE_INTERRUPTED"},
		{nil, map[string]any{"pending_f3_rebase": journal}, "REBASE_INTERRUPTED"},
	} {
		stateRequireCode(t, RequireOpen(tc.run, tc.item, false, false), tc.code)
	}
	stateMust(t, RequireOpen(nil, map[string]any{"pending_f3_rebase": journal}, true, false))
	stateMust(t, RequireOpen(nil, map[string]any{"pending_recast": journal}, false, true))
}
