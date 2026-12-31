package worktree_occ

import (
	"reflect"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func configuredBase(target, base string, previous *worktree.BranchInstanceSnapshot, options worktree.BranchConfigureOptions) (string, error) {
	specified := base != vocab.MainRef
	if options.BaseSpecified != nil {
		specified = *options.BaseSpecified
	}
	if previous != nil && !specified {
		return previous.Contract.BaseRef, nil
	}
	normalized, err := NormalizeBaseRef(base)
	if err == nil && previous != nil && !options.Reset && normalized != previous.Contract.BaseRef {
		return "", vocab.NewError("child", "BASE_BRANCH_IMMUTABLE", target)
	}
	return normalized, err
}

func requireContractChange(state *State, target string, previous *worktree.BranchInstanceSnapshot, c worktree.BranchContract) error {
	scopes, err := ActiveScopes(state, target)
	if err == nil && len(scopes) > 0 && (previous == nil || !reflect.DeepEqual(previous.Contract, c)) {
		return vocab.NewError("child", "OPEN_LEASES", target)
	}
	return err
}

// BranchConfigure applies a contract under the branch policy lock. Only a reset
// may replace an instance. Ordinary changes invalidate the last gate evidence.
func BranchConfigure(repo string, state *State, target string, c worktree.BranchContract, options worktree.BranchConfigureOptions) (worktree.BranchInstanceSnapshot, error) {
	var zero worktree.BranchInstanceSnapshot
	c, err := ordinaryContract(target, c)
	if err != nil {
		return zero, err
	}
	unlock, err := BranchPolicy(repo, state, target, "")
	if err != nil {
		return zero, err
	}
	defer unlock()
	var previous *worktree.BranchInstanceSnapshot
	tip, err := RefOID(repo, target)
	if err == nil && tip != "" {
		previous, err = LoadBranchSnapshot(state, target)
	}
	if err != nil {
		return zero, err
	}
	if options.Reset {
		if err := RequireClear(state, target, "child", nil); err != nil {
			return zero, err
		}
	}
	base, err := configuredBase(target, c.BaseRef, previous, options)
	if err != nil {
		return zero, err
	}
	if err := checkBaseChain(repo, state, target, base); err != nil {
		return zero, err
	}
	coordinator, err := resolveCoordinator(state, previous, base, options.Coordinator, options.Reset)
	if err != nil {
		return zero, err
	}
	c.BaseRef = base
	if err := requireContractChange(state, target, previous, c); err != nil {
		return zero, err
	}
	_, _, _, child, err := Child(repo, state, target, c, coordinator)
	if err != nil {
		return zero, err
	}
	if options.Reset {
		replacement := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_"+UUID4Hex())
		replacement.Contract = c
		replacement.Coordinator = coordinator
		return replacement, SaveBranchSnapshot(state, replacement, SaveSnapshotOptions{Replaces: child.InstanceID})
	}
	if reflect.DeepEqual(child.Contract, c) {
		return *child, nil
	}
	child.Contract = c
	child.ContractVersion++
	child.GateVerifiedSHA = nil
	child.GateVerifiedContractVersion = nil
	return *child, SaveBranchSnapshot(state, *child, SaveSnapshotOptions{})
}
