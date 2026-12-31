package worktree_occ

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"testing"
)

func TestStageProofContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_stage_proof.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Digest string
		Cases  []struct {
			Version        int
			Instance, Goal string
			Follows        bool
		}
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	original := map[string]any{"spec_version": 1, "spec": map[string]any{"instance_id": "i", "goal": "doc"}}
	for _, c := range fixture.Cases {
		row := map[string]any{"spec_version": c.Version, "spec": map[string]any{"instance_id": c.Instance, "goal": c.Goal}}
		if got := SpecFollows(original, row); got != c.Follows {
			t.Fatalf("follows %v: %v", c, got)
		}
	}
	pending := map[string]any{"old_staged_oid": nil, "generation": 3, "target_tip": "new", "spec_version": 1, "spec_sha256": fixture.Digest}
	row := maps.Clone(original)
	row["generation"], row["dispatch_kind"], row["base_sha"], row["expected_head_sha"] = 3, "worker", "new", "new"
	if got, err := MatchesRebaseRound(pending, row); err != nil || !got {
		t.Fatalf("frozen round: %t %v", got, err)
	}
	for field, bad := range map[string]any{"spec_version": 2, "generation": 2, "dispatch_kind": "manual", "base_sha": "old", "expected_head_sha": "old", "spec": map[string]any{"instance_id": "i", "goal": "new"}} {
		modified := maps.Clone(row)
		modified[field] = bad
		if got, err := MatchesRebaseRound(pending, modified); err != nil || got {
			t.Fatalf("accepted %s: %v %v", field, got, err)
		}
	}
	delete(pending, "old_staged_oid")
	if got, err := MatchesRebaseRound(pending, row); err != nil || got {
		t.Fatalf("missing stage key: %t %v", got, err)
	}
}

func TestStagedReferenceRetirement(t *testing.T) {
	repo, _, left, right, _ := journalRepo(t)
	ref := StagedRef("job", "slice")
	run := map[string]any{"run_id": "job"}
	item := map[string]any{"slice_id": "slice", "head_sha": left, "pending_stage": left}
	check := func(retiring, ok bool) {
		t.Helper()
		got, err := CheckedStage(repo, run, item, retiring)
		if ok {
			if got != left || err != nil {
				t.Fatalf("checked stage %q %v", got, err)
			}
		} else {
			journalError(t, err, "STAGE_SHA_MISMATCH")
		}
	}
	check(false, true)
	item["staged_oid"] = left
	check(false, false)
	item["pending_stage"] = nil
	check(false, false)
	check(true, true)
	journalGit(t, repo, "update-ref", ref, right)
	check(true, false)
	journalError(t, Retire(repo, run, item, left), "STAGE_SHA_MISMATCH")
	journalGit(t, repo, "update-ref", ref, left)
	check(false, true)
	item["head_sha"] = right
	check(false, false)
	item["head_sha"] = left
	lock := filepath.Join(repo, ".git", ref+".lock")
	if err := os.WriteFile(lock, nil, 0600); err != nil {
		t.Fatal(err)
	}
	journalError(t, Retire(repo, run, item, left), "GIT_FAILED")
	if item["staged_oid"] != left {
		t.Fatal("failed deletion cleared ledger")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := Retire(repo, run, item, left); err != nil {
		t.Fatal(err)
	}
	if actual, err := RefOID(repo, ref); actual != "" || err != nil || item["staged_oid"] != nil {
		t.Fatalf("ref %q stage %v error %v", actual, item, err)
	}
	item["pending_stage"] = left
	if err := Retire(repo, run, item, left); err != nil || item["pending_stage"] != nil {
		t.Fatalf("retry %v %v", item, err)
	}
	missing := filepath.Join(repo, "absent")
	_, err := CheckedStage(missing, run, item, false)
	journalError(t, err, "GIT_FAILED")
	journalError(t, Retire(missing, run, item, left), "GIT_FAILED")
}
