package worktree_occ

import (
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func reconcileParent(state *State, receipt worktree.MergeReceipt) error {
	child := receipt.MergedChild
	if child == nil {
		return nil
	}
	parent, err := LoadBranchSnapshot(state, string(receipt.DestRef))
	if err != nil || parent == nil || receipt.ParentInstanceID == nil || *receipt.ParentInstanceID != parent.InstanceID {
		return err
	}
	if child.ParentAfter != receipt.MainAfter || child.VerifiedSHA != receipt.VerifiedSHA {
		return mergeConflict(string(receipt.VerifiedSHA))
	}
	for _, row := range parent.MergedChildren {
		if row.InstanceID == child.InstanceID && row.ParentAfter == child.ParentAfter {
			return nil
		}
	}
	parent.MergedChildren = append(parent.MergedChildren, *child)
	return SaveBranchSnapshot(state, *parent, SaveSnapshotOptions{})
}

func sealRuns(state *State, receipt worktree.MergeReceipt) error {
	for _, id := range receipt.RunIDs {
		run, err := state.Run(id, false)
		if err != nil {
			return err
		}
		if run != nil && run["target_ref"] == string(receipt.TargetRef) && run["instance_id"] == receipt.InstanceID && run["merged_verified_sha"] == nil {
			run["merged_verified_sha"] = string(receipt.VerifiedSHA)
			if _, err := SaveRun(state, run); err != nil {
				return err
			}
		}
	}
	return nil
}

func sealChild(repo string, state *State, j PendingMerge, receipt map[string]any, cleanup bool) error {
	owner := mergeOwner(receipt)
	child, err := LoadBranchSnapshot(state, owner.target)
	if err != nil || child == nil || child.InstanceID != owner.instance {
		return err
	}
	tip, err := RefOID(repo, owner.target)
	if err != nil {
		return err
	}
	if cleanup || j.Record["cleanup"] == true {
		if tip == owner.verified {
			if cleanup {
				if err := markCleanup(j.PendingPath, receipt); err != nil {
					return err
				}
			}
			return CleanupChild(repo, state, owner.target, owner.verified)
		}
		if tip == "" {
			removed, err := recoverRemovedChild(repo, state, owner.target)
			if removed || err != nil {
				return err
			}
		}
	}
	oid := vocab.CommitOID(owner.verified)
	if child.MergedVerifiedSHA != nil && *child.MergedVerifiedSHA == oid {
		return nil
	}
	history, err := ReadJSON(historyPath(j.Path))
	if err != nil {
		return err
	}
	var opts SaveSnapshotOptions
	if history != nil && history["target_ref"] == owner.target && history["instance_id"] == owner.instance && history["verified_sha"] == owner.verified {
		opts.EndedAt, _ = history["merged_at"].(string)
	}
	child.MergedVerifiedSHA = &oid
	return SaveBranchSnapshot(state, *child, opts)
}

// A missing ref alone does not prove the linked checkout was removed.
func recoverRemovedChild(repo string, state *State, target string) (bool, error) {
	registered, err := RegisteredChild(repo, state, target)
	if err != nil || registered != "" {
		return false, err
	}
	return true, DeleteBranchSnapshot(state, target)
}

func markCleanup(path string, receipt map[string]any) error {
	row, err := ReadJSON(path)
	if err != nil || row["cleanup"] == true {
		return err
	}
	row = maps.Clone(receipt)
	row["cleanup"] = true
	return WriteJSON(path, row)
}

// finishMergeJournal deliberately seals the runs before publishing the receipt.
// From that point retries reuse it and finish owner-specific cleanup.
func finishMergeJournal(repo string, state *State, j PendingMerge, cleanup bool) (worktree.MergeReceipt, error) {
	var zero worktree.MergeReceipt
	row := maps.Clone(j.Record)
	delete(row, "cleanup")
	previous, err := ReadMerge(j.Path)
	if err != nil {
		return zero, err
	}
	receipt, err := MergeReceipt(j.Path, row)
	if err != nil {
		return zero, err
	}
	owner := mergeOwner(row)
	if previous != nil && (previous["instance_id"] != owner.instance || previous["target_ref"] != owner.target || previous["verified_sha"] != owner.verified) {
		return zero, mergeConflict(owner.verified)
	}
	if previous == nil && receipt.MainAfter != receipt.VerifiedSHA {
		if err := checkComposite(repo, string(receipt.MainBefore), owner.verified, string(receipt.MainAfter)); err != nil {
			return zero, err
		}
	}
	if err := reconcileParent(state, receipt); err != nil {
		return zero, err
	}
	if err := sealRuns(state, receipt); err != nil {
		return zero, err
	}
	if previous == nil {
		if err := WriteJSON(j.Path, row); err != nil {
			return zero, err
		}
	}
	if receipt.DelegationID != nil && *receipt.DelegationID != "" {
		if err := FinishMerge(state, row); err != nil {
			return zero, err
		}
	}
	if err := sealChild(repo, state, j, row, cleanup); err != nil {
		return zero, err
	}
	if err := closeJournal(repo, j.Path, j.PendingPath, row); err != nil {
		return zero, err
	}
	return receipt, nil
}

func pendingOwners(pending []PendingMerge, skipPending string) (map[string]bool, error) {
	recovered := make(map[string]bool)
	for _, j := range pending {
		if j.PendingPath == skipPending {
			continue
		}
		var owners struct {
			RunIDs []string `json:"run_ids"`
		}
		if err := DecodeRecord(map[string]any{"run_ids": j.Record["run_ids"]}, &owners); err != nil {
			return nil, err
		}
		for _, runID := range owners.RunIDs {
			id, err := vocab.ParseRunID(runID, "merge")
			if err != nil {
				return nil, err
			}
			recovered[string(id)] = true
		}
	}
	return recovered, nil
}

func BranchRuns(state *State, target string) (map[string]map[string]any, error) {
	runs, err := Runs(state)
	if err != nil {
		return nil, err
	}
	selected := map[string]map[string]any{}
	for _, run := range runs {
		if run["target_ref"] == target {
			selected[run["run_id"].(string)] = run
		}
	}
	return selected, nil
}

func finishPending(repo string, state *State, pending []PendingMerge, skipPending string) error {
	for _, j := range pending {
		if j.PendingPath != skipPending {
			if _, err := finishMergeJournal(repo, state, j, false); err != nil {
				return err
			}
		}
	}
	return nil
}

func FinishIncludedMerges(repo string, state *State, pending []PendingMerge, skipPending string) (map[string]bool, error) {
	recovered, err := pendingOwners(pending, skipPending)
	if err != nil {
		return nil, err
	}
	return recovered, finishPending(repo, state, pending, skipPending)
}

// BranchPolicy locks every run in the publication set in stable order and
// recovers the included merges before allowing the branch to be changed.
func BranchPolicy(repo string, state *State, target, runID string) (func(), error) {
	return BranchPolicyWithLocks(repo, state, target, runID, state.Locks())
}

// BranchPolicyWithLocks keeps one scope for a caller that must also retire a
// previous run. Recovery can already hold that run's lock.
func BranchPolicyWithLocks(repo string, state *State, target, runID string, locks *Locks) (func(), error) {
	policy, err := locks.PolicyLock()
	if err != nil {
		return nil, err
	}
	releases := []func(){policy}
	release := func() {
		for _, unlock := range slices.Backward(releases) {
			unlock()
		}
	}
	pending, err := IncludedPendingMerges(repo, state, []string{target}, []string{target})
	if err != nil {
		release()
		return nil, err
	}
	ids, err := pendingOwners(pending, "")
	if err != nil {
		release()
		return nil, err
	}
	if runID != "" {
		ids[runID] = true
	}
	for _, id := range slices.Sorted(maps.Keys(ids)) {
		unlock, err := locks.RunLock(id)
		if err != nil {
			release()
			return nil, err
		}
		releases = append(releases, unlock)
	}
	if err := finishPending(repo, state, pending, ""); err != nil {
		release()
		return nil, err
	}
	return release, nil
}

func ActiveBranch(repo string, state *State, target string) (worktree.BranchInstanceSnapshot, error) {
	paths, err := pendingMergePaths(state)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	if len(paths) > 0 {
		release, err := BranchPolicy(repo, state, target, "")
		if err != nil {
			return worktree.BranchInstanceSnapshot{}, err
		}
		defer release()
	}
	return CheckActiveBranch(repo, state, target)
}
