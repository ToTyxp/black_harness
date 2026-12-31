package worktree_occ

import (
	"encoding/json"
	"maps"
	"math"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/primitives/batchedits"
)

func TestImportContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_imports.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Head, Base, Error string
			Imported, Staged  *string
			Export            map[string]any
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo := t.TempDir()
	journalGit(t, repo, "init", "-q", "-b", "main")
	for _, c := range f.Cases {
		run := map[string]any{"run_id": "r", "base_sha": c.Base}
		item := map[string]any{"slice_id": "one", "head_sha": c.Head, "base_sha": c.Base, "rounds": []any{}}
		exported, err := PendingExport(repo, run, item, false)
		if c.Error != "" {
			journalError(t, err, c.Error)
			continue
		}
		if err != nil || exported != nil || c.Export != nil {
			t.Fatalf("pending %v %v", exported, err)
		}
		if oid, err := RebaseSource(repo, run, item); err != nil || oid != "" || c.Staged != nil {
			t.Fatalf("stage %v %v", oid, err)
		}
		if oid, imported, err := StageRecastSource(repo, run, item, nil); err != nil || oid != "" || imported != "" || c.Imported != nil {
			t.Fatalf("recast %v %v %v", oid, imported, err)
		}
		if _, _, err := StageRecastSource(filepath.Join(repo, "absent"), run, item, nil); err == nil {
			t.Fatal("missing repository")
		}
	}
}

func TestInterruptedImportProof(t *testing.T) {
	repo, _, run, item, row := stageScenario(t)
	tip := row["pinned_oid"].(string)
	ref := importRef(run, item)
	row["state"], row["fence_ok"], row["ok"], row["staged"] = "started", nil, false, false
	journalGit(t, repo, "update-ref", ref, tip)
	if got, err := InterruptedImport(repo, run, item); err != nil || got != tip {
		t.Fatalf("published export %q, %#v", got, err)
	}
	_, err := RebaseSource(repo, run, item)
	journalError(t, err, "CANDIDATE_REBUILD_REQUIRED")
	stale := maps.Clone(row)
	stale["spec_version"] = 2
	row["round_id"], row["candidate_round_id"] = "r2", "r2"
	item["rounds"] = []any{stale, row}
	text := "test"
	tip2, err := Export(repo, run, item, row, []batchedits.BatchEdit{{Op: "create", Path: "src/one", New: &text}}, "")
	if err != nil {
		t.Fatal(err)
	}
	row["pinned_oid"] = tip2
	journalGit(t, repo, "update-ref", ref, tip2)
	_, err = InterruptedImport(repo, run, item)
	journalError(t, err, "STAGED_CHAIN_MISMATCH")
	journalGit(t, repo, "update-ref", ref, tip)
	_, err = InterruptedImport(repo, run, item)
	if err == nil {
		t.Fatal("wrong round was claimed")
	}
	item["rounds"] = []any{row}
	row["round_id"], row["candidate_round_id"] = "r1", "r1"
	row["spec_version"] = 2
	_, err = InterruptedImport(repo, run, item)
	journalError(t, err, "STAGED_CHAIN_MISMATCH")
	row["spec_version"] = 1
	row["pinned_oid"] = "other"
	row["state"] = "finished"
	row["ok"] = false
	if _, err = InterruptedImport(repo, run, item); err == nil {
		t.Fatal("unproven round")
	}
	item["rounds"] = []any{}
	if _, err = InterruptedImport(repo, run, item); err == nil {
		t.Fatal("no binding")
	}
	item["rounds"] = []any{row}
	item["retired_workspace"] = true
	delete(row, "candidate_delta")
	delete(row, "dynamic_read_pins")
	delete(row, "pinned_oid")
	_, err = InterruptedImport(repo, run, item)
	journalError(t, err, "CANDIDATE_MISMATCH")
	journalGit(t, repo, "update-ref", ref, tip2)
	_, err = InterruptedImport(repo, run, item)
	journalError(t, err, "GIT_FENCE_DENY")
	missing := filepath.Join(repo, "absent")
	if _, err = InterruptedImport(missing, run, item); err == nil {
		t.Fatal("read failure ignored")
	}
	item["recovery"] = map[string]any{}
	if importRoundFollows(item, 0, row, item, false) {
		t.Fatal("accepted missing generation step")
	}
}

func TestImportAndResume(t *testing.T) {
	repo, _, run, item, row := stageScenario(t)
	tip := row["pinned_oid"].(string)
	if got, err := ResumeExport(repo, run, item); err != nil || got["pinned_oid"] != tip {
		t.Fatalf("resume %v %#v", got, err)
	}
	if got := journalGit(t, repo, "rev-parse", importRef(run, item)); got != tip {
		t.Fatal(got)
	}
	item["head_sha"] = tip
	row["fence_ok"] = true
	if got, err := ResumeExport(repo, run, item); err != nil || got != nil {
		t.Fatalf("already imported %v %v", got, err)
	}
	if _, err := ResumeExport(filepath.Join(repo, "absent"), run, item); err == nil {
		t.Fatal("missing repository")
	}
	delete(row, "dynamic_read_pins")
	row["fence_ok"] = nil
	if _, err := ResumeExport(repo, run, item); err == nil {
		t.Fatal("missing proof")
	}
}

func TestPendingRebaseCandidate(t *testing.T) {
	repo, _, run, item, row := stageScenario(t)
	base := run["base_sha"].(string)
	tip := row["pinned_oid"].(string)
	digest, err := Digest(row["spec"])
	if err != nil {
		t.Fatal(err)
	}
	pending := map[string]any{"old_staged_oid": nil, "target_tip": base, "old_head_sha": base, "generation": 1, "spec_version": 1, "spec_sha256": digest}
	item["pending_f3_rebase"] = pending
	if _, err := ImportCandidate(repo, run, item, row); err != nil {
		t.Fatalf("rebase import %#v", err)
	}
	for _, retiring := range []bool{true, false} {
		got, err := PendingExport(repo, run, item, retiring)
		if err != nil || got["pinned_oid"] != tip {
			t.Fatalf("retiring %v: %v %#v", retiring, got, err)
		}
	}
	other := maps.Clone(row)
	other["pinned_oid"] = "other"
	item["rounds"] = []any{row, other}
	pending["spec_sha256"] = "wrong"
	_, err = PendingExport(repo, run, item, false)
	journalError(t, err, "STAGED_CHAIN_MISMATCH")
	_, err = ImportCandidate(repo, run, item, row)
	journalError(t, err, "CANDIDATE_MISMATCH")
	row["spec"] = math.NaN()
	if _, err = PendingExport(repo, run, item, false); err == nil {
		t.Fatal("bad digest")
	}
	if _, err = ImportCandidate(repo, run, item, row); err == nil {
		t.Fatal("bad digest")
	}
	item["pending_rebase"] = pending
	if _, err = PendingExport(repo, run, item, false); err == nil {
		t.Fatal("overlapping journals")
	}
	if _, err = ImportCandidate(repo, run, item, row); err == nil {
		t.Fatal("overlapping journals")
	}
}

func TestStageRecastEvidence(t *testing.T) {
	repo, _, run, item, row := verifiedScenario(t)
	tip := row["pinned_oid"].(string)
	item["staged_oid"] = tip
	item["staged_round_id"] = "r1"
	journalGit(t, repo, "update-ref", StagedRef("batch", "one"), tip)
	journalGit(t, repo, "update-ref", importRef(run, item), tip)
	if oid, err := RebaseSource(repo, run, item); oid != tip || err != nil {
		t.Fatalf("source %s %#v", oid, err)
	}
	if oid, imported, err := StageRecastSource(repo, run, item, nil); err != nil || oid != tip || imported != "" {
		t.Fatalf("retirement %s %s %#v", oid, imported, err)
	}
	item["generation"] = 2
	if _, err := checkStageSource(run, item, tip, map[string]any{"old_staged_oid": tip, "generation": 2}); err != nil {
		t.Fatal(err)
	}
	_, err := RebaseSource(repo, run, item)
	journalError(t, err, "STAGED_CHAIN_MISMATCH")
	_, _, err = StageRecastSource(repo, run, item, nil)
	journalError(t, err, "STAGED_CHAIN_MISMATCH")
}
