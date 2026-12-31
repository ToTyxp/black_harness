package worktree_occ

import (
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
)

func TestOCCSpecContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occspec.json")
	stateMust(t, err)
	for _, raw := range f["cases"].([]any) {
		row := rowMap(raw)
		actual, err := Spec(row["raw"])
		stateMust(t, err)
		if !reflect.DeepEqual(actual, row["expected"]) {
			t.Errorf("normalized %#v want %#v", actual, row["expected"])
		}
		actual["instance_id"] = "private"
		projected, err := SpecFields(actual)
		stateMust(t, err)
		if !reflect.DeepEqual(projected, row["expected"]) {
			t.Errorf("projected %#v", projected)
		}
	}
}

func TestInvalidOCCSpec(t *testing.T) {
	for _, raw := range []any{
		"wrong", map[string]any{"unknown": true, "bad": 0},
		map[string]any{"scope": nil}, map[string]any{"scope": map[string]any{"permit": "f"}},
		map[string]any{"scope": map[string]any{"allowed": []any{false}}},
		map[string]any{"scope": map[string]any{"allowed": []string{"../src"}}},
		map[string]any{"scope": map[string]any{"allowed": []string{"[ab]"}}},
		map[string]any{"intent": 1}, map[string]any{"effort": 5}, map[string]any{"effort": "invalid"},
		map[string]any{"plan": true}, map[string]any{"context_refs": true},
		map[string]any{"context_refs": []string{" "}}, map[string]any{"context_refs": []string{"../bad"}},
		map[string]any{"edits": "bad"}, worktree.SliceSpec{Edits: []batchedits.BatchEdit{{Op: "bad"}}},
	} {
		_, err := Spec(raw)
		if err == nil {
			t.Errorf("accepted invalid spec: %+v", raw)
			continue
		}
		stateRequireCode(t, err, "BAD_SLICE_SPEC")
	}
	_, err := SpecFields(map[string]any{"edits": false})
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestOCCTypedSpec(t *testing.T) {
	start, end, newText := 1, 2, "hello"
	typed := worktree.SliceSpec{
		Intent: "update", VerifyCmd: "go test",
		Scope: worktree.SliceScope{Allowed: []string{"a"}},
		Edits: []batchedits.BatchEdit{{Op: "edit", New: &newText, Path: "a", StartLine: &start, EndLine: &end}},
	}
	value, err := Spec(typed)
	stateMust(t, err)
	row := rowMap(value["edits"].([]any)[0])
	if row["start_line"] != 1 || row["end_line"] != 2 || row["new"] != newText || row["old"] != nil {
		t.Fatalf("wrong edit: %#v", row)
	}
	scope, err := Spec(map[string]any{"scope": typed.Scope})
	stateMust(t, err)
	if !reflect.DeepEqual(scope["scope"], value["scope"]) {
		t.Fatal(scope)
	}
}

func TestOCCManifest(t *testing.T) {
	repo := t.TempDir()
	raw := []map[string]any{{"slice_id": "z", "intent": "fix"}, {"slice_id": "A", "spec": worktree.SliceSpec{VerifyCmd: "explicit"}}}
	verify, session := "go test", "session"
	rows, err := WorkSlices(raw, &verify, &session)
	stateMust(t, err)
	manifest, err := BuildManifest(repo, rows, "task")
	stateMust(t, err)
	if !slices.Equal(manifest.Order, []string{"z", "A"}) || rowMap(manifest.Specs["z"])["verify_cmd"] != verify || rowMap(manifest.Specs["A"])["verify_cmd"] != "explicit" || rowMap(manifest.Specs["A"])["agy_session_dir"] != session || raw[0]["verify_cmd"] != nil {
		t.Fatal(manifest)
	}
	for _, tc := range []struct {
		inputs []map[string]any
		code   string
	}{
		{nil, "INVALID_SLICES"},
		{[]map[string]any{nil}, "INVALID_SLICE"},
		{[]map[string]any{{"slice_id": "s", "intent": "a", "spec": map[string]any{}}}, "AMBIGUOUS_SPEC"},
		{[]map[string]any{{"slice_id": "s"}, {"slice_id": "S"}}, "DUPLICATE_SLICE"},
		{[]map[string]any{{"slice_id": "s", "invalid": true}}, "BAD_SLICE_SPEC"},
	} {
		_, err = BuildManifest(repo, tc.inputs, "task")
		stateRequireCode(t, err, tc.code)
	}
	if _, err = BuildManifest(repo, raw, "bad..id"); err == nil {
		t.Fatal("invalid ref accepted")
	}
	for _, input := range []map[string]any{
		{"slice_id": ".."}, {"slice_id": "s", "agy_session_dir": "other"},
		{"slice_id": "s", "spec": worktree.SliceSpec{Edits: []batchedits.BatchEdit{{Op: "bad"}}}},
	} {
		if _, err = WorkSlices([]map[string]any{input}, &verify, &session); err == nil {
			t.Fatalf("accepted %+v", input)
		}
	}
}
