package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/primitives/batchedits"
)

func stageScenario(t *testing.T) (string, *State, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	repo, state, j := journalScenario(t)
	base := j.Record["main_after"].(string)
	text := "test"
	edits := []batchedits.BatchEdit{{Op: "create", Path: "src/one", New: &text}}
	run := map[string]any{"run_id": "batch", "instance_id": "i", "target_ref": "refs/heads/feat/topic", "goal": "batch goal", "base_sha": base, "manifest": map[string]any{"one": map[string]any{}}}
	spec := map[string]any{"instance_id": "i", "scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}}
	row := map[string]any{"base_sha": base, "round_id": "r1", "dispatch_kind": "worker", "candidate_round_id": "r1", "turn": map[string]any{"ok": true, "worker_state": "completed", "deliverables": Manifest(edits)}, "spec": spec, "head_sha": base, "expected_head_sha": base, "dynamic_read_pins": []any{}, "generation": 1, "spec_version": 1, "state": "finished", "ended_at": "now"}
	item := map[string]any{"ready": true, "slice_id": "one", "spec": spec, "rounds": []any{row}, "head_sha": base, "generation": 1, "spec_version": 1, "base_sha": base}
	run["slices"] = map[string]any{"one": item}
	tip, err := Export(repo, run, item, row, edits, "")
	if err != nil {
		t.Fatal("export", err)
	}
	row["pinned_oid"] = tip
	return repo, state, run, item, row
}

func verifiedScenario(t *testing.T) (string, *State, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	repo, state, run, item, row := stageScenario(t)
	tip := row["pinned_oid"]
	row["ok"], row["fence_ok"], row["full_commits"], row["head_sha"] = true, true, []any{tip}, tip
	item["head_sha"] = tip
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	return repo, state, run, item, row
}

func TestStageReceiptContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_stage.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Auto             bool
			Result, Expected map[string]any
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, _ := journalScenario(t)
	for _, c := range f.Cases {
		got, err := StageReceipt(repo, state, "absent", "one", c.Result, c.Auto)
		if err != nil || !reflect.DeepEqual(got, c.Expected) {
			t.Fatalf("receipt %#v %v want %#v", got, err, c.Expected)
		}
	}
}

func TestStagePublication(t *testing.T) {
	repo, state, run, item, row := verifiedScenario(t)
	out, err := StageReceipt(repo, state, "batch", "one", map[string]any{"ok": true, "metric": 7}, true)
	if err != nil || out["staged"] != true || out["staged_oid"] != row["pinned_oid"] || out["metric"] != 7 {
		t.Fatalf("stage %v %#v", out, err)
	}
	again, err := Stage(repo, state, "batch", "one")
	if err != nil || again["round_id"] != "r1" {
		t.Fatalf("retry %v %v", again, err)
	}
	ref := StagedRef("batch", "one")
	journalGit(t, repo, "update-ref", "-d", ref)
	_, err = Stage(repo, state, "batch", "one")
	journalError(t, err, "STAGE_SHA_MISMATCH")
	_, err = Stage(filepath.Join(repo, "absent"), state, "batch", "one")
	journalError(t, err, "GIT_FAILED")
	item["pending_stage"] = row["pinned_oid"]
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	if got, err := Stage(repo, state, "batch", "one"); err != nil || got["staged_oid"] != row["pinned_oid"] {
		t.Fatalf("resume %v %#v", got, err)
	}
}

func TestStageFailureBoundaries(t *testing.T) {
	repo, state, run, item, row := verifiedScenario(t)
	_, err := Stage(repo, state, "batch", "missing")
	if err == nil {
		t.Fatal("unknown slice")
	}
	_, err = verifiedStage(run, item, nil, "")
	journalError(t, err, "NO_VERIFIED_ROUND")
	item["spec_version"] = 2
	_, err = verifiedStage(run, item, row, "")
	journalError(t, err, "SPEC_VERSION_CONFLICT")
	item["spec_version"] = 1
	item["staged_oid"] = "existing"
	if _, err = verifiedStage(run, item, row, ""); err == nil {
		t.Fatal("closed slice staged")
	}
	delete(item, "staged_oid")
	checkFailed := func() {
		t.Helper()
		if err := state.SaveRun(run); err != nil {
			t.Fatal(err)
		}
		if _, err := Stage(repo, state, "batch", "one"); err == nil {
			t.Fatal("expected stage failure")
		}
	}
	item["pending_recast"] = map[string]any{"reason": "bad"}
	checkFailed()
	delete(item, "pending_recast")
	item["pending_rebase"] = map[string]any{"old": "x"}
	checkFailed()
	item["pending_f3_rebase"] = map[string]any{"old": "y"}
	checkFailed()
	delete(item, "pending_f3_rebase")
	delete(item, "pending_rebase")
	run["landed"] = map[string]any{"landed_oid": "done"}
	checkFailed()
	delete(run, "landed")
	row["ok"] = false
	checkFailed()
	row["ok"] = true
	ref := StagedRef("batch", "one")
	journalGit(t, repo, "update-ref", ref, "HEAD")
	checkFailed()
	journalGit(t, repo, "update-ref", "-d", ref)
	delete(row, "dynamic_read_pins")
	checkFailed()
	row["dynamic_read_pins"] = []any{}
	bad := NewState(filepath.Join(repo, "file"), "")
	if _, err := publishStage(repo, bad, run, item, ref); err == nil {
		t.Fatal("stage journal failure hidden")
	}
	if _, err := publishStage(repo, state, run, item, "bad ref"); err == nil {
		t.Fatal("invalid ref")
	}
	delete(item, "pending_stage")
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	dir, err := state.Subdir("runs", false)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if _, err := StageReceipt(repo, state, "batch", "one", map[string]any{"ok": true}, true); err == nil {
		t.Fatal("stage lost write failure")
	}
}
