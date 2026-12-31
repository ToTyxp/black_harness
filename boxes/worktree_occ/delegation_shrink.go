package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) ShrinkDelegation(repo, branch string, allow []string) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return nil, err
	}
	scope, err := delegationPatterns(allow, "SCOPE_SHRINK_DENIED")
	if err != nil {
		return nil, err
	}
	release, err := BranchPolicy(repo, state, target, "")
	if err != nil {
		return nil, err
	}
	defer release()
	if _, err = CheckActiveBranch(repo, state, target); err != nil {
		return nil, err
	}
	lease, err := shrinkCandidate(state, target, scope)
	if err != nil {
		return nil, err
	}
	return narrowDelegation(repo, state, target, scope, *lease)
}

func shrinkCandidate(state *State, target string, scope []string) (*worktree.DelegationLease, error) {
	lease, err := RequireActiveBranch(state, target, nil, nil)
	if err != nil {
		return nil, err
	}
	if lease == nil {
		return nil, vocab.NewError("delegate", "DELEGATION_NOT_FOUND", target)
	}
	narrower, err := narrowerScope(scope, lease.WriteScope)
	if err != nil {
		return nil, err
	}
	if !narrower {
		return nil, shrinkDenied(target)
	}
	if err := requireWorkerCoverage(state, target, scope); err != nil {
		return nil, err
	}
	return lease, nil
}

func narrowDelegation(repo string, state *State, target string, scope []string, lease worktree.DelegationLease) (map[string]any, error) {
	tip, err := RefOID(repo, target)
	if err != nil {
		return nil, err
	}
	dirty, err := delegationDirty(ChildPath(state, target), tip)
	if err != nil {
		return nil, err
	}
	if err := checkDelegatedFiles(repo, tip, lease, scope, dirty); err != nil {
		return nil, err
	}
	lease.WriteScope = scope
	lease.UpdatedTS = leaseTime()
	return commitNarrowing(repo, state, target, tip, lease)
}

func commitNarrowing(repo string, state *State, target, tip string, lease worktree.DelegationLease) (map[string]any, error) {
	current, err := RefOID(repo, target)
	if err != nil {
		return nil, err
	}
	if current != tip {
		return nil, vocab.NewError("delegate", "BRANCH_CAS_FAILED", target)
	}
	if err := SaveDelegation(state, lease); err != nil {
		return nil, err
	}
	return delegationResponse(lease)
}

func delegationResponse(lease worktree.DelegationLease) (map[string]any, error) {
	view, err := RecordMap(lease)
	if err != nil {
		return nil, err
	}
	view["ok"] = true
	return view, nil
}
