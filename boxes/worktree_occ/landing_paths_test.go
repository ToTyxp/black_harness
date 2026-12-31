package worktree_occ

import (
	"path/filepath"
	"testing"
)

func TestLandingPathOwners(t *testing.T) {
	used := map[string]landedPath{}
	if err := addPathGroup(used, []string{"x/Y/f", "single"}); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"x/y", "X/Y/b", "single/b"} {
		journalError(t, addPathGroup(used, []string{name}), "BATCH_CONFLICT")
	}
	owners := pathOwners{}
	owners.add("x/y", "one")
	heads := map[string]any{"one": "tip"}
	files := []string{"X/y"}
	shared, _, newly := owners.incrementalOwners(files, map[string]bool{}, heads, "two", false)
	if !shared["X/y"] || !newly["x/y"] {
		t.Fatalf("overlap %v %v", shared, newly)
	}
	for _, submitted := range []bool{false, true} {
		_, checks, more := owners.incrementalOwners(files, newly, heads, "two", submitted)
		if len(more) != 0 || !checks["two"] || !checks["one"] {
			t.Fatalf("checks %v %v", checks, more)
		}
	}
}
func TestLandingPreviousDelta(t *testing.T) {
	repo, base, left, _, _ := journalRepo(t)
	used := map[string]landedPath{}
	owners := pathOwners{}
	commits := []map[string]any{{"source_oid": left, "slice_id": "one"}}
	if err := priorPaths(repo, base, left, commits, used, owners); err != nil || used["file"].name != "file" || !owners["file"]["one"] {
		t.Fatalf("changes %v %v %v", used, owners, err)
	}
	if err := priorPaths(repo, "bad", left, nil, used, owners); err == nil {
		t.Fatal("missing delta")
	}
	used["file"] = landedPath{"file", true}
	journalError(t, priorPaths(repo, base, left, nil, used, owners), "BATCH_CONFLICT")
	commits[0]["source_oid"] = "bad"
	if err := priorPaths(repo, base, left, commits, map[string]landedPath{}, owners); err == nil {
		t.Fatal("unknown prior source")
	}
}
func TestLandingSourceErrors(t *testing.T) {
	repo, _, run, item, row := landingScenario(t, true)
	check := func() error {
		_, err := replaySlice(repo, run["base_sha"].(string), run, item, map[string]landedPath{})
		return err
	}
	if _, err := replaySlice(filepath.Join(repo, "missing"), "", run, item, nil); err == nil {
		t.Fatal("missing git")
	}
	tip := item["staged_oid"]
	item["staged_oid"] = "wrong"
	journalError(t, check(), "STAGE_SHA_MISMATCH")
	item["staged_oid"] = tip
	item["staged_round_id"] = "bad"
	journalError(t, check(), "STAGED_CHAIN_MISMATCH")
	item["staged_round_id"] = "r1"
	row["ok"] = false
	journalError(t, check(), "STAGED_CHAIN_MISMATCH")
	row["ok"] = true
	delete(row, "dynamic_read_pins")
	if err := check(); err == nil {
		t.Fatal("audit accepted missing pins")
	}
	row["dynamic_read_pins"] = []any{}
	item["recovery"] = map[string]any{"read_pins": "bad"}
	if err := check(); err == nil {
		t.Fatal("bad recovery read pins")
	}
	delete(item, "recovery")
	_, err := replaySlice(repo, run["base_sha"].(string), run, item, map[string]landedPath{"src": {name: "src"}})
	journalError(t, err, "BATCH_CONFLICT")
	item["lease"] = map[string]any{"state": "ABSORBED"}
	if latest, err := landingAttempt(item); err != nil || latest["pinned_oid"] != tip {
		t.Fatal("missing absorbed attempt")
	}
}
