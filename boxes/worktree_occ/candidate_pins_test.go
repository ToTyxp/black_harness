package worktree_occ

import (
	"errors"
	"maps"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type candidateRecord = map[string]any

func candidateFixture(t *testing.T, id string) candidateRecord {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + id + ".json")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	return raw.(candidateRecord)
}
func candidateError(t *testing.T, err error, phase, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Phase != phase || failure.Code != code {
		t.Fatalf("expected %s/%s, got %v", phase, code, err)
	}
}

func TestCandidatePinsContract(t *testing.T) {
	fixture := candidateFixture(t, "occpins")
	cases := fixture["cases"].([]any)
	first := cases[0].(candidateRecord)
	attempt := candidateRecord{"base_sha": "base", "round_id": "r3", "dispatch_kind": "reverify", "dynamic_read_pins": []any{}}
	if err := Reuse(first["item"].(candidateRecord), attempt); err != nil || !reflect.DeepEqual(attempt, first["expect"]) {
		t.Fatalf("reuse %v: %v", attempt, err)
	}
	next := cases[1].(candidateRecord)
	fresh := candidateRecord{"dynamic_read_pins": []any{}}
	if err := InheritPins(fresh, next["source"].(candidateRecord), []string{"a"}); err != nil || !reflect.DeepEqual(fresh, next["expect"]) {
		t.Fatalf("inherit %v: %v", fresh, err)
	}
	if err := InheritPins(fresh, candidateRecord{}, nil); err == nil {
		t.Fatal("missing source pins")
	}
	retired := candidateRecord{"retired_imports": []string{"a"}, "recasts": []candidateRecord{{"previous_head_source": "imported_ref", "previous_head_sha": "b"}, {"abandoned_imported_oid": "c"}}}
	if got := RetiredImports(retired); !reflect.DeepEqual(candidateList(got), fixture["retired"]) {
		t.Fatalf("retired %v", got)
	}
}

func TestCandidateOwnerBinding(t *testing.T) {
	edit := candidateRecord{"op": "create", "path": "path", "new": "a"}
	spec := candidateRecord{"edits": []candidateRecord{edit}}
	original := candidateRecord{"spec": spec, "round_id": "r1", "dispatch_kind": "worker", "base_sha": "base", "pinned_oid": "tip", "candidate_delta": candidateRecord{}, "dynamic_read_pins": []any{}}
	item := candidateRecord{"rounds": []any{original}, "spec": spec, "head_sha": "tip"}
	attempt := candidateRecord{"base_sha": "base", "pinned_oid": "tip", "candidate_round_id": "r1", "dynamic_read_pins": []any{}}
	if row, err := Owner(item, attempt, nil); err != nil || row["round_id"] != "r1" {
		t.Fatal(row, err)
	}
	if changed, err := EditsChanged(spec, candidateRecord{}); err != nil || !changed {
		t.Fatal("edit removal not detected")
	}
	different := maps.Clone(edit)
	different["new"] = "b"
	item["spec"] = candidateRecord{"edits": []candidateRecord{different}}
	_, err := Owner(item, attempt, nil)
	candidateError(t, err, "audit", "CANDIDATE_REBUILD_REQUIRED")
	item["spec"] = candidateRecord{"edits": []any{}}
	_, err = Owner(item, attempt, nil)
	candidateError(t, err, "audit", "CANDIDATE_REBUILD_REQUIRED")
	if _, err := EditsChanged(item["spec"].(candidateRecord), spec); err == nil {
		t.Fatal("bad frozen edits")
	}
	_, err = Owner(item, candidateRecord{}, nil)
	candidateError(t, err, "audit", "CANDIDATE_REBUILD_REQUIRED")
	delete(original, "dynamic_read_pins")
	_, err = Owner(item, attempt, nil)
	candidateError(t, err, "audit", "CANDIDATE_REBUILD_REQUIRED")
	attempt["base_sha"] = "different"
	_, err = Owner(item, attempt, nil)
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
	original["dynamic_read_pins"] = []any{}
	original["candidate_round_id"] = "absent"
	original["fence_ok"] = true
	attempt["base_sha"] = "base"
	candidateError(t, Reuse(item, attempt), "audit", "GIT_FENCE_DENY")
	original["fence_ok"] = false
	attempt["dispatch_kind"] = "reverify"
	candidateError(t, Reuse(item, attempt), "reverify", "NO_COMPLETED_CANDIDATE")
	if err := Reuse(candidateRecord{}, candidateRecord{}); err != nil {
		t.Fatal(err)
	}
}

func TestInheritedReadPinIsFrozen(t *testing.T) {
	pin := candidateRecord{"path": "a", "blob_oid": "original"}
	source := candidateRecord{"dynamic_read_pins": []any{pin}}
	next := candidateRecord{"dynamic_read_pins": []any{}}
	if err := InheritPins(next, source, nil); err != nil {
		t.Fatal(err)
	}
	next["dynamic_read_pins"].([]any)[0].(candidateRecord)["blob_oid"] = "changed"
	if pin["blob_oid"] != "original" {
		t.Fatal("later round changed its source read pin")
	}
}
