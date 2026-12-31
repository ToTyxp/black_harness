package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// A damaged or stale branch must not grant authority to a guard lookup.
func resolveChildWorktree(repo string, state *State, branch string) *guard.BranchWorktreeStatus {
	target, err := ChildRef(branch)
	if err != nil {
		return nil
	}
	snapshot, err := LoadBranchSnapshot(state, target)
	if err != nil {
		return nil
	}
	return branchBinding(repo, state, target, snapshot)
}

func branchBinding(repo string, state *State, target string, snapshot *worktree.BranchInstanceSnapshot) *guard.BranchWorktreeStatus {
	var err error
	status := guard.NewBranchWorktreeStatus(ChildPath(state, target), false)
	if snapshot != nil {
		actual, err := RegisteredChild(repo, state, target)
		if err != nil {
			return nil
		}
		status.Registered = actual != ""
		status.Protect = slices.Clone(snapshot.Contract.Protect)
		status.BaseRef = snapshot.Contract.BaseRef
		if !applyDelegationStatus(&status, state, *snapshot) {
			return nil
		}
	}
	active, err := ActiveScopes(state, target)
	if err != nil {
		return nil
	}
	status.ActiveDelegationScopes = append([][]string{}, active...)
	status.ActiveWorkerScopes, err = WorkerScopes(state, target)
	if err != nil {
		return nil
	}
	return &status
}

func applyDelegationStatus(status *guard.BranchWorktreeStatus, state *State, snapshot worktree.BranchInstanceSnapshot) bool {
	if snapshot.Contract.DelegationID == nil || *snapshot.Contract.DelegationID == "" {
		return true
	}
	lease, err := ForChild(state, snapshot)
	if err != nil {
		return false
	}
	status.DelegationID = lease.DelegationID
	status.DelegationGeneration = lease.Generation
	status.DelegationState = string(lease.State)
	status.DelegationParentRef = snapshot.Contract.BaseRef
	status.AllowedScope = slices.Clone(lease.WriteScope)
	return true
}

func runMatchesBranch(state *State, runID, branch string, requiredProtect []string, patch *worktree.SlicePatch) bool {
	if _, err := vocab.ParseRunID(runID, "worktree"); err != nil {
		return false
	}
	target, err := ChildRef(branch)
	if err != nil {
		return false
	}
	identity, err := Instance(state, target)
	if err != nil || identity == "" {
		return false
	}
	run, err := state.Run(runID, true)
	if err != nil || identity != run["instance_id"] || run["target_ref"] != target {
		return false
	}
	if _, err = RequireActiveBranch(state, target, run, nil); err != nil {
		return false
	}
	required, err := ProtectionKeys(requiredProtect)
	if err != nil {
		return false
	}
	items := rowMap(run["slices"])
	if patch != nil {
		item := rowMap(items[patch.SliceID])
		if _, reserved := item["reservation"]; !reserved && item["ready"] != true {
			return false
		}
		value, err := PatchedSpec(item, run, patch.Patch)
		if err != nil {
			return false
		}
		allowed, _ := specStrings(rowMap(value["scope"])["allowed"])
		_, err = RequireActiveBranch(state, target, run, allowed)
		return err == nil && CoversProtection(value, required)
	}
	if len(required) == 0 {
		return true
	}
	if len(items) == 0 {
		return false
	}
	for _, raw := range items {
		item := rowMap(raw)
		if _, recorded := item["staged_oid"]; !recorded || !CoversProtection(rowMap(item["spec"]), required) {
			return false
		}
		if suppliedString(item["staged_oid"]) && !CoversProtection(rowMap(StagedRound(item)["spec"]), required) {
			return false
		}
	}
	return true
}
