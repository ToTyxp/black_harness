package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestRestoreGroupContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_reconcile.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			One, Two     string
			Reservations bool
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	for _, c := range f.Cases {
		run, _ := groupJournalFixture()
		if err := RestoreGroup(run); err != nil {
			t.Fatal(err)
		}
		items := run["slices"].(map[string]any)
		for sid, expected := range map[string]string{"one": c.One, "two": c.Two} {
			row := items[sid].(map[string]any)["lease"].(map[string]any)
			if row["state"] != expected {
				t.Fatalf("%s: %v", sid, row)
			}
		}
		if _, exists := run["publication_leases"]; exists != c.Reservations {
			t.Fatal("reservations not removed")
		}
	}
	if err := RestoreGroup(map[string]any{}); err != nil {
		t.Fatal(err)
	}
	run, _ := groupJournalFixture()
	delete(run["slices"].(map[string]any), "one")
	if err := RestoreGroup(run); err == nil {
		t.Fatal("missing anchor")
	}
	run, _ = groupJournalFixture()
	run["slices"].(map[string]any)["two"].(map[string]any)["lease"] = nil
	_, groupErr := GroupRows(run, run["pending_f3_landing"].(map[string]any))
	if groupErr != nil {
		t.Fatal(groupErr)
	}
	journalError(t, RestoreGroup(run), "LEASE_MISMATCH")
}

func TestReconcileLanding(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	checkout, _, tip, child, err := Child(repo, state, target, snapshot.DefaultBranchContract(), "agy")
	if err != nil {
		t.Fatal(err)
	}
	landed := journalGit(t, repo, "commit-tree", tip+"^{tree}", "-p", tip, "-m", "prepared")
	run := map[string]any{"run_id": "job", "target_ref": target, "child_wt": checkout, "instance_id": child.InstanceID, "slices": map[string]any{}}
	pending := map[string]any{"target_ref": target, "current_tip": tip, "landed_oid": landed}
	run["partial_landed"] = map[string]any{"landed_oid": tip}
	run["pending_f3_landing"] = pending
	run["prepared_oid"] = landed
	ref := PreparedRef(run)
	journalGit(t, repo, "update-ref", ref, tip)
	if ok, err := ReconcileLanding(repo, state, run); err != nil || ok {
		t.Fatalf("cancel: %t %v", ok, err)
	}
	if oid, err := RefOID(repo, ref); err != nil || oid != "" {
		t.Fatalf("stale ref %s %v", oid, err)
	}
	stored, err := state.Run("job", true)
	if err != nil || stored["prepared_oid"] != nil || stored["pending_f3_landing"] != nil {
		t.Fatalf("journal: %v %v", stored, err)
	}
	if err := RecordLanding(repo, state, run, pending); err != nil {
		t.Fatal(err)
	}
	lock := filepath.Join(repo, ".git", ref+".lock")
	if err := os.WriteFile(lock, nil, 0600); err != nil {
		t.Fatal(err)
	}
	_, err = ReconcileLanding(repo, state, run)
	journalError(t, err, "GIT_FAILED")
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := Advance(repo, target, tip, landed, AdvanceOptions{RequireCheckout: true}); err != nil {
		t.Fatal(err)
	}
	if ok, err := ReconcileLanding(repo, state, run); err != nil || !ok {
		t.Fatalf("published %v %v", ok, err)
	}
	if _, err := CheckInstance(state, target, child.InstanceID); err != nil {
		t.Fatal(err)
	}
	_, err = CheckInstance(state, target, "other")
	journalError(t, err, "BRANCH_INSTANCE_MISMATCH")
	oid := vocab.CommitOID(landed)
	child.MergedVerifiedSHA = &oid
	if err := SaveBranchSnapshot(state, *child, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	_, err = CheckInstance(state, target, child.InstanceID)
	journalError(t, err, "RUN_CLOSED")
	_, err = ReconcileLanding(filepath.Join(repo, "absent"), state, run)
	journalError(t, err, "GIT_FAILED")
	pending["current_tip"] = "unknown"
	_, err = ReconcileLanding(repo, state, run)
	journalError(t, err, "GIT_FAILED")
	run["child_wt"] = "wrong"
	_, err = ReconcileLanding(repo, state, run)
	journalError(t, err, "WORKTREE_MISMATCH")
	run["prepared_oid"] = "wrong"
	_, err = ReconcileLanding(repo, state, run)
	journalError(t, err, "LEASE_MISMATCH")
	run["pending_landing"] = pending
	if _, err = ReconcileLanding(repo, state, run); err == nil {
		t.Fatal("overlapping journals")
	}
}

func TestLandingOwnershipErrors(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	tip := j.Record["main_after"].(string)
	base := j.Record["main_before"].(string)
	_, err := CheckInstance(NewState(filepath.Join(repo, "file"), ""), target, "i")
	if err == nil {
		t.Fatal("bad snapshot store")
	}
	_, err = CheckInstance(state, target+"--dep-x", "i")
	if err == nil {
		t.Fatal("invalid delegation")
	}
	_, err = reconcileCheckout(repo, repo, target, base, tip)
	journalError(t, err, "BRANCH_CAS_FAILED")
	_, err = reconcileCheckout(filepath.Join(repo, "absent"), repo, target, base, tip)
	journalError(t, err, "GIT_FAILED")
	_, err = reconcileCheckout(repo, repo, vocab.MainRef, tip, base)
	journalError(t, err, "BRANCH_CAS_FAILED")
	_, err = restoreOrConfirmCheckout(repo, repo, vocab.MainRef, tip, "unknown", tip)
	journalError(t, err, "GIT_FAILED")
	other := journalGit(t, repo, "commit-tree", base+"^{tree}", "-p", base, "-m", "other")
	if ok, err := reconcileCheckout(repo, repo, vocab.MainRef, base, other); ok || err != nil {
		t.Fatalf("advanced separately: %t %v", ok, err)
	}
}
