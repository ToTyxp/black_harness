package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestPreparedLandingContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_prepared.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Reference, Drift string
		Protect          []string
		Cases            []struct{ Last, Partial, Prepared, Expected string }
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal("invalid fixture", err)
	}
	run := map[string]any{"run_id": "run1"}
	for _, c := range fixture.Cases {
		run["landed"], run["partial_landed"], run["prepared_oid"] = nil, nil, c.Prepared
		if c.Partial != "" {
			run["partial_landed"] = map[string]any{"landed_oid": c.Partial}
		}
		if c.Last != "" {
			run["landed"] = map[string]any{"landed_oid": c.Last}
		}
		if PreparedRef(run) != fixture.Reference || PreparedOID(run) != c.Expected {
			t.Fatalf("run %v expected %q", run, c.Expected)
		}
	}
	snap := worktree.BranchInstanceSnapshot{ContractVersion: 2, Contract: worktree.BranchContract{Protect: []string{"docs/**"}}}
	protect, err := PublicationProtection(run, snap)
	if err != nil || !slices.Equal(protect, fixture.Protect) {
		t.Fatalf("protection %v %v", protect, err)
	}
	run["request"] = map[string]any{}
	run["contract_version"] = 1
	_, err = PublicationProtection(run, snap)
	journalError(t, err, fixture.Drift)
}

func TestPreparedReferenceJournal(t *testing.T) {
	repo, base, left, right, after := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	if err := RequireLandingAncestor(repo, base, left); err != nil {
		t.Fatal(err)
	}
	journalError(t, RequireLandingAncestor(repo, left, right), "BATCH_CONFLICT")
	run := map[string]any{"run_id": "run1", "instance_id": "i", "target_ref": "refs/heads/topic", "slices": map[string]any{}}
	ref := PreparedRef(run)
	for _, partial := range []bool{true, false} {
		prepared := map[string]any{"partial": partial, "landed_oid": after, "current_tip": left, "target_ref": run["target_ref"]}
		want := "pending_f3_landing"
		if partial {
			prepared["lease_id"] = "lease1"
			want = "pending_landing"
		}
		if err := RecordLanding(repo, state, run, prepared); err != nil {
			t.Fatalf("record %v: %v", partial, err)
		}
		disk, err := state.Run("run1", true)
		if err != nil || disk[want] == nil || disk["prepared_oid"] != after || journalGit(t, repo, "rev-parse", ref) != after {
			t.Fatalf("not published: %v %v", disk, err)
		}
		journalError(t, RecordLanding(repo, state, run, prepared), "LANDING_PENDING")
		if err := finishLanding(repo, state, run, prepared); err != nil {
			t.Fatal(err)
		}
		if oid, err := RefOID(repo, ref); err != nil || oid != "" || run[want] != nil || run["prepared_oid"] != nil || (run["partial_landed"] != nil) != partial {
			t.Fatalf("finish %v %v %v", oid, err, run)
		}
	}
	journalGit(t, repo, "update-ref", ref, left)
	if err := clearPrepared(repo, run); err != nil || journalGit(t, repo, "rev-parse", ref) != left {
		t.Fatal("removed unrelated ref", err)
	}
	missing := filepath.Join(repo, "missing")
	journalError(t, RecordLanding(missing, state, run, nil), "GIT_FAILED")
	conflict := map[string]any{"run_id": "run1", "pending_landing": map[string]any{"lease_id": "one"}, "pending_f3_landing": map[string]any{"lease_id": "two"}}
	if err := RecordLanding(repo, state, conflict, nil); err == nil {
		t.Fatal("accepted conflicting journals")
	}
	bad := NewState(filepath.Join(repo, "file"), "")
	prepared := map[string]any{"landed_oid": after}
	if err := RecordLanding(repo, bad, run, prepared); err == nil {
		t.Fatal("ignored failed WAL write")
	}
	if err := finishLanding(repo, bad, run, prepared); err == nil {
		t.Fatal("ignored failed settlement")
	}
}
