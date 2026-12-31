package worktree_occ

import (
	"path/filepath"
	"reflect"
	"testing"
)

func TestOCCRecastPortContract(t *testing.T) {
	e, repo := engineRepo(t)
	opts, _ := batchExample(t)
	receipt, err := e.BatchInit(repo, opts)
	stateMust(t, err)
	f, err := ReadJSON("../../tests/fixtures/occrecastport.json")
	stateMust(t, err)
	expected := rowMap(rowMap(f["cases"].([]any)[0])["expected"])
	base := rowMap(receipt["run"])["base_sha"]
	expected["head_sha"], expected["previous_head_sha"] = base, base
	got, err := e.RecastSlice(repo, *opts.RunID, "first", "baseline")
	stateMust(t, err)
	if !reflect.DeepEqual(got, expected) {
		t.Fatalf("got %#v want %#v", got, expected)
	}
}

func TestOCCRecastPortErrors(t *testing.T) {
	e, repo := engineRepo(t)
	for _, tc := range []struct{ root, id string }{{repo, ".."}, {repo, "missing"}, {filepath.Join(repo, "missing"), "run"}} {
		if _, err := e.RecastSlice(tc.root, tc.id, "s", "test"); err == nil {
			t.Fatal(tc)
		}
	}
	_, s, err := e.repository(repo)
	stateMust(t, err)
	stateMust(t, s.SaveRun(map[string]any{"run_id": "r", "target_ref": "refs/heads/feat/task--dep-x", "delegation_generation": 1}))
	_, err = e.RecastSlice(repo, "r", "s", "test")
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	release, err := s.Locks().SliceLock("r", "s", false)
	stateMust(t, err)
	_, err = e.RecastSlice(repo, "r", "s", "test")
	release()
	stateRequireCode(t, err, "SLICE_LOCK_BUSY")
}
