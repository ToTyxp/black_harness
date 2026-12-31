package worktree_occ

import (
	"maps"
	"reflect"
	"slices"
	"testing"
)

func TestOCCBindSpecContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occbindspec.json")
	stateMust(t, err)
	for _, raw := range fixture["cases"].([]any) {
		row := rowMap(raw)
		patterns, _ := specStrings(row["patterns"])
		want, _ := specStrings(row["keys"])
		keys, err := ProtectionKeys(patterns)
		stateMust(t, err)
		if !slices.Equal(slices.Sorted(maps.Keys(keys)), want) {
			t.Fatal(keys, want)
		}
		value := map[string]any{"scope": map[string]any{"protected": patterns}}
		if !CoversProtection(value, keys) {
			t.Fatalf("not covered: %v", keys)
		}
	}
	for _, raw := range []any{nil, []string{"../bad"}, []string{"[ss]"}} {
		if CoversProtection(map[string]any{"scope": map[string]any{"protected": raw}}, map[string]bool{"[ß]": true}) {
			t.Fatalf("unexpected coverage %v", raw)
		}
	}
}

func TestOCCBindFrozenValues(t *testing.T) {
	value, err := Spec(map[string]any{
		"plan": "user", "goal": "requested",
		"scope": map[string]any{"allowed": []string{"src/**"}, "protected": []string{"keep"}},
		"edits": []any{map[string]any{"op": "create", "path": "src/a", "new": "hello"}},
	})
	stateMust(t, err)
	free, err := BindSpec(value, nil)
	if err != nil || !reflect.DeepEqual(value, free) {
		t.Fatal(free, err)
	}
	contract := map[string]any{"plan": "fixed", "agy_session_dir": "session", "protect": []any{"keep", "private"}}
	run := map[string]any{"contract_version": 1, "instance_id": "id", "branch_contract": contract, "prior_review": "review"}
	item := map[string]any{"spec": value}
	got, err := PatchedSpec(item, run, map[string]any{"intent": "change"})
	stateMust(t, err)
	if got["intent"] != "change" || got["plan"] != "fixed" || got["goal"] != nil || got["prior_review"] != "review" || got["agy_session_dir"] != "session" || got["instance_id"] != "id" || got["contract_version"] != 1 {
		t.Fatal(got)
	}
	if !reflect.DeepEqual(rowMap(got["scope"])["protected"], []any{"keep", "private"}) || !reflect.DeepEqual(rowMap(value["scope"])["protected"], []any{"keep"}) || value["goal"] != "requested" {
		t.Fatal(got, value)
	}
	_, err = PatchedSpec(item, run, map[string]any{"unknown": true})
	stateRequireCode(t, err, "BAD_SLICE_SPEC")
	_, err = PatchedSpec(map[string]any{"spec": map[string]any{"edits": true}}, run, nil)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	_, err = BindSpec(map[string]any{}, run)
	stateRequireCode(t, err, "BAD_SLICE_SPEC")
	for _, bad := range []any{true, []string{"../invalid"}, []string{"src/a"}} {
		contract["protect"] = bad
		_, err = BindSpec(value, run)
		stateRequireCode(t, err, "BAD_SLICE_SPEC")
	}
}
