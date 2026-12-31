package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func CheckInstance(state *State, target, expected string) (worktree.BranchInstanceSnapshot, error) {
	var zero worktree.BranchInstanceSnapshot
	if _, err := RequireActiveBranch(state, target, nil, nil); err != nil {
		return zero, err
	}
	snap, err := LoadBranchSnapshot(state, target)
	if err != nil {
		return zero, err
	}
	if snap == nil || snap.InstanceID != expected {
		return zero, vocab.NewError("land", "BRANCH_INSTANCE_MISMATCH", target)
	}
	if snap.MergedVerifiedSHA != nil {
		return zero, vocab.NewError("land", "RUN_CLOSED", target)
	}
	return *snap, nil
}

// RestoreGroup moves the anchor and every reservation back to the slices in
// memory. The caller commits the complete recovery in one run snapshot.
func RestoreGroup(run map[string]any) error {
	pending, _ := run["pending_f3_landing"].(map[string]any)
	if pending["mode"] != "absorb_group" {
		return nil
	}
	rows, err := GroupRows(run, pending)
	if err != nil {
		return err
	}
	items := run["slices"].(map[string]any)
	if anchor, ok := pending["anchor_lease"].(map[string]any); ok {
		item, _ := items[anchor["slice_id"].(string)].(map[string]any)
		delete(item, "lease")
	}
	delete(run, "publication_leases")
	for _, row := range rows {
		sid := row["slice_id"].(string)
		item, _ := items[sid].(map[string]any)
		if _, claimed := item["lease"]; item == nil || claimed || row["state"] != "SUBMITTED" {
			return vocab.NewError("lease", "LEASE_MISMATCH", sid)
		}
		item["lease"] = row
	}
	return nil
}

// ReconcileLanding returns true only after proving publication and checkout
// consistency. Leave the journal intact on an ambiguous or interrupted update.
func ReconcileLanding(repo string, state *State, run map[string]any) (bool, error) {
	pending, err := PendingLanding(run)
	if err != nil {
		return false, err
	}
	anchor, err := RefOID(repo, PreparedRef(run))
	if err != nil {
		return false, err
	}
	target := run["target_ref"].(string)
	landed, _ := pending["landed_oid"].(string)
	partial, _ := run["partial_landed"].(map[string]any)
	prior, _ := partial["landed_oid"].(string)
	if landed == "" || pending["target_ref"] != target || run["prepared_oid"] != landed || (anchor != "" && anchor != landed && anchor != prior) {
		return false, vocab.NewError("lease", "LEASE_MISMATCH", run["run_id"].(string))
	}
	checkout, err := requireJournalChild(repo, state, run, target)
	if err != nil {
		return false, err
	}
	published, err := reconcileCheckout(repo, checkout, target, pending["current_tip"].(string), landed)
	if err != nil {
		return false, err
	}
	if anchor != "" && anchor == prior && prior != landed {
		_, err = Git(repo, "update-ref", "--no-deref", "-d", PreparedRef(run), prior)
	}
	if err != nil || published {
		return published && err == nil, err
	}
	if err := clearPrepared(repo, run); err != nil {
		return false, err
	}
	return false, settleJournal(state, run)
}

func requireJournalChild(repo string, state *State, run map[string]any, target string) (string, error) {
	checkout, err := RegisteredChild(repo, state, target)
	if err == nil && (checkout == "" || checkout != run["child_wt"]) {
		return "", vocab.NewError("lease", "WORKTREE_MISMATCH", target)
	}
	return checkout, err
}

func reconcileCheckout(repo, checkout, target, current, landed string) (bool, error) {
	tip, err := RefOID(repo, target)
	if err != nil {
		return false, err
	}
	for _, end := range []string{tip, landed} {
		if end == "" {
			return false, vocab.NewError("lease", "BRANCH_CAS_FAILED", target)
		}
		ok, err := Ancestor(repo, current, end)
		if err != nil {
			return false, err
		}
		if !ok {
			return false, vocab.NewError("lease", "BRANCH_CAS_FAILED", target)
		}
	}
	return restoreOrConfirmCheckout(repo, checkout, target, current, landed, tip)
}

func restoreOrConfirmCheckout(repo, checkout, target, current, landed, tip string) (bool, error) {
	published, err := Ancestor(repo, landed, tip)
	if err != nil {
		return false, err
	}
	if published {
		_, err = NeedsCheckoutUpdate(checkout, target, tip, tip, false)
		return err == nil, err
	}
	if tip != current {
		landed = tip
	}
	return false, RestoreCheckout(repo, checkout, target, tip, landed)
}
