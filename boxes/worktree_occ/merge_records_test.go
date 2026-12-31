package worktree_occ

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
)

func TestMergeRecordsContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_merge_records.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Target, Instance, Code string }
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	_, _, j := journalScenario(t)
	dir, tip := filepath.Dir(j.Path), j.Record["verified_sha"].(string)
	j.Record["instance_id"] = "inst_gone"
	j.Record["target_ref"] = "refs/heads/feat/gone"
	path := filepath.Join(dir, tip+".json")
	marker(t, path, j.Record)
	for _, c := range f.Cases {
		files, err := mergeRecords(dir, c.Target, "", tip, "")
		if c.Code != "" {
			journalError(t, err, c.Code)
			continue
		}
		if err != nil || files.record()["instance_id"] != c.Instance || files.path != path {
			t.Fatalf("cleanup retry %v %v", files, err)
		}
	}
}

func TestMergeRecordResolution(t *testing.T) {
	_, _, j := journalScenario(t)
	dir, target, tip := filepath.Dir(j.Path), j.Record["target_ref"].(string), j.Record["verified_sha"].(string)
	path, pending := filepath.Join(dir, tip+".json"), filepath.Join(dir, "."+tip+".pending")
	marker(t, pending, j.Record)
	if err := os.Chmod(dir, 0100); err != nil {
		t.Fatal(err)
	}
	_, denied := mergeRecords(dir, target, "", tip, "")
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if denied == nil {
		t.Fatal("used incomplete history")
	}
	got, err := mergeRecords(dir, target, "", tip, "")
	if err != nil || got.pendingPath != pending || got.record()["instance_id"] != "inst_j" {
		t.Fatal(got, err)
	}
	_, err = mergeRecords(dir, "other", "", tip, tip)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	q := QualifiedMergeKey(target, "fresh", tip)
	qualified := filepath.Join(dir, q+".json")
	got, err = mergeRecords(dir, target, "fresh", tip, tip)
	if err != nil || got.path != qualified || got.record() != nil {
		t.Fatalf("expected unused owner: %v %v", got, err)
	}
	marker(t, qualified, j.Record)
	_, err = mergeRecords(dir, target, "fresh", tip, tip)
	journalError(t, err, "BRANCH_INSTANCE_MISMATCH")
	marker(t, qualified, []any{})
	if _, err = mergeRecords(dir, target, "fresh", tip, tip); err == nil {
		t.Fatal("malformed instance receipt")
	}
	next := maps.Clone(j.Record)
	next["instance_id"] = "fresh"
	marker(t, qualified, next)
	marker(t, path, j.Record)
	old := time.Unix(10, 0)
	if err := os.Chtimes(path, old, old); err != nil {
		t.Fatal(err)
	}
	got, err = mergeRecords(dir, target, "", tip, "")
	if err != nil || got.path != qualified {
		t.Fatalf("latest: %v %v", got, err)
	}
	marker(t, path, map[string]any{})
	_, err = mergeRecords(dir, target, "", tip, "")
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	if _, err := latestReceipt([]worktree.MergeReceipt{{MergeRecord: ""}}); err == nil {
		t.Fatal("unreadable receipt ignored")
	}
}
func TestRecordedRunDisposition(t *testing.T) {
	repo, state, j := journalScenario(t)
	tip := j.Record["verified_sha"].(string)
	base := j.Record["main_before"].(string)
	run := map[string]any{"run_id": "job", "instance_id": "i", "target_ref": j.Record["target_ref"], "slices": map[string]any{}, "planned_slices": []any{"one", "two"}}
	landing := map[string]any{"landed_oid": tip, "slice_heads": map[string]any{"one": tip}, "partial": true}
	run["pending_f3_landing"] = landing
	runs := map[string]map[string]any{"job": run, "stale": {"instance_id": "old"}, "empty": {"instance_id": "i"}}
	if got, err := mergeDispositions(repo, state, runs, "i", base); err != nil || len(got) != 0 {
		t.Fatalf("unpublished: %v %v", got, err)
	}
	got, err := mergeDispositions(repo, state, runs, "i", tip)
	if stale, err := mergeDispositions(repo, state, runs, "i", base); err != nil || len(stale) != 0 {
		t.Fatalf("stale landing %v %v", stale, err)
	}
	if err != nil || got["job"]["one"] != "engine_landed" || got["job"]["two"] != "coordinator_resolved" || len(got) != 1 {
		t.Fatalf("evidence: %v %v", got, err)
	}
	if _, err := mergeDispositions(repo, state, runs, "i", "missing"); err == nil {
		t.Fatal("invalid verification tip")
	}
	run["pending_landing"] = landing
	if _, err := mergeDispositions(repo, state, runs, "i", "missing"); err == nil {
		t.Fatal("missing publication")
	}
	if _, err := mergeDispositions(repo, NewState(filepath.Join(repo, "file"), ""), runs, "i", tip); err == nil {
		t.Fatal("failed save ignored")
	}
	run["pending_landing"], run["pending_f3_landing"] = landing, landing
	if _, err := mergeDispositions(repo, state, runs, "i", tip); err == nil {
		t.Fatal("ambiguous journals")
	}
}
