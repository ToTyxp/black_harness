package worktree_occ

import (
	"errors"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) OpenDelegation(repo string, opts worktree.OpenDelegationOptions) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(opts.Branch)
	if err != nil {
		return nil, err
	}
	child, err := deputyRef(target, opts.DeputyID)
	if err != nil {
		return nil, err
	}
	scope, err := e.delegationScope(repo, opts)
	if err != nil {
		return nil, err
	}
	release, err := BranchPolicy(repo, state, target, "")
	if err != nil {
		return nil, err
	}
	defer release()
	parent, err := CheckActiveBranch(repo, state, target)
	if err != nil {
		return nil, err
	}
	return openDeputy(repo, state, parent, child, scope, opts)
}

func deputyProtection(parent, extra []string) ([]string, error) {
	protect, err := delegationPatterns(extra, "INVALID_SCOPE")
	if err != nil {
		return nil, err
	}
	for _, p := range slices.Concat(parent, protect) {
		if strings.Contains(p, ",") {
			return nil, vocab.NewError("delegate", "INVALID_LOCK_VALUE", "Comma in protect pattern")
		}
	}
	return protect, nil
}

// Recover an interrupted publish before consulting either namespace. An
// existing Git ref and a detached snapshot both reserve the branch name.
func pendingDeputy(repo string, state *State, child string) (string, error) {
	path, err := InstancePath(state, child, true)
	if err != nil {
		return "", err
	}
	pending := strings.TrimSuffix(path, ".json") + ".pending"
	if err := RecoverOpen(repo, state, pending); err != nil {
		return "", err
	}
	oid, err := RefOID(repo, child)
	if err != nil {
		return "", err
	}
	var existing *worktree.BranchInstanceSnapshot
	if oid == "" {
		existing, err = LoadBranchSnapshot(state, child)
		if err != nil {
			return "", err
		}
	}
	if oid != "" || existing != nil {
		return "", vocab.NewError("delegate", "DELEGATION_EXISTS", child)
	}
	return pending, nil
}

func openDeputy(repo string, state *State, parent worktree.BranchInstanceSnapshot, child string, scope []string, opts worktree.OpenDelegationOptions) (map[string]any, error) {
	protect, err := deputyProtection(parent.Contract.Protect, opts.Protect)
	if err != nil {
		return nil, err
	}
	pending, err := pendingDeputy(repo, state, child)
	if err != nil {
		return nil, err
	}
	lease, branch, err := prepareDelegation(repo, state, parent, child, scope, protect, opts)
	if err != nil {
		return nil, err
	}
	header, err := deputyHeader(repo, lease.ChildBranch, lease.ParentBranch, lease.DelegationID, lease.Protect)
	if err != nil {
		return nil, err
	}
	result, err := publishDelegation(repo, state, pending, lease, branch)
	if err != nil {
		return nil, err
	}
	result["lock_header"] = header
	return result, nil
}

func prepareDelegation(repo string, state *State, parent worktree.BranchInstanceSnapshot, child string, scope, protect []string, opts worktree.OpenDelegationOptions) (worktree.DelegationLease, worktree.BranchInstanceSnapshot, error) {
	var lease worktree.DelegationLease
	var branch worktree.BranchInstanceSnapshot
	target := string(parent.TargetRef)
	occupied, err := OccupiedScopes(state, target, nil)
	if err != nil {
		return lease, branch, err
	}
	if _, err := CheckScope(scope, occupied); err != nil {
		return lease, branch, err
	}
	identity := childInstancePrefix + UUID4Hex()
	key := DelegationID(identity)
	contract, err := delegationContract(parent, key, scope, protect, opts)
	if err != nil {
		return lease, branch, err
	}
	tip, err := RefOID(repo, target)
	if err != nil {
		return lease, branch, err
	}
	pins, err := ReadPins(repo, tip, opts.ReadPins)
	if err != nil {
		return lease, branch, err
	}
	branch = snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(child), identity)
	branch.Contract, branch.Coordinator = contract, parent.Coordinator
	now := leaseTime()
	lease = worktree.DelegationLease{
		DelegationID: key, ParentBranch: vocab.ShortBranchName(target),
		ParentInstanceID: parent.InstanceID, ParentContractVersion: parent.ContractVersion,
		ChildBranch: vocab.ShortBranchName(child), ChildInstanceID: identity, BaseSHA: tip,
		Generation: 1, State: worktree.DelegationActive, WriteScope: slices.Clone(scope),
		ReadPins: append([]worktree.ReadPin{}, pins...), Protect: append([]string{}, contract.Protect...),
		Gate: opts.Gate, Goal: opts.Goal, CreatedTS: now, UpdatedTS: now, DirtyPaths: []string{},
	}
	return lease, branch, nil
}

// The pending record pins the entire operation. Readers can bind a snapshot
// only after its lease has been made durable.
func publishDelegation(repo string, state *State, pending string, lease worktree.DelegationLease, branch worktree.BranchInstanceSnapshot) (result map[string]any, err error) {
	result, err = RecordMap(lease)
	if err != nil {
		return nil, err
	}
	if err = WriteJSON(pending, result); err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, RecoverOpen(repo, state, pending)) }()
	wt, _, base, err := PrepareChildWorktree(repo, state, string(branch.TargetRef), lease.BaseSHA, true)
	if err != nil {
		return nil, err
	}
	if err = saveDeputy(repo, state, base, lease, branch); err != nil {
		return nil, err
	}
	result["ok"], result["child_wt"] = true, wt
	return result, nil
}

func saveDeputy(repo string, state *State, base string, lease worktree.DelegationLease, branch worktree.BranchInstanceSnapshot) error {
	target := vocab.HeadsPrefix + lease.ParentBranch
	tip, err := RefOID(repo, target)
	if err != nil {
		return err
	}
	if base != lease.BaseSHA || tip != lease.BaseSHA {
		return vocab.NewError("delegate", "BRANCH_CAS_FAILED", target)
	}
	if err := SaveDelegation(state, lease); err != nil {
		return err
	}
	return SaveBranchSnapshot(state, branch, SaveSnapshotOptions{})
}
