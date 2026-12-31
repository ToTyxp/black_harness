package securityguard

import (
	"errors"
	"os"
	"path/filepath"
	"slices"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func delegationNamespace(path string) bool {
	return filepath.Base(path) == vocab.DelegationWorktreesDir && filepath.Base(filepath.Dir(path)) == vocab.ChildWorktreesDir
}

func validBoundWorktree(repo string, status guard.BranchWorktreeStatus) bool {
	if !filepath.IsAbs(status.ChildWT) {
		return false
	}
	child := runtimeenv.ResolvePath(status.ChildWT)
	managed, err := TouchesWorktreeRoot(child)
	if err != nil {
		return false
	}
	if managed {
		delegated := delegationNamespace(filepath.Dir(child))
		if delegationNamespace(child) || delegated != (status.DelegationID != "") {
			return false
		}
	}
	return child != filepath.Dir(child) && child != runtimeenv.ResolvePath(repo)
}

func cloneScopes(groups [][]string) [][]string {
	cloned := slices.Clone(groups)
	for i, patterns := range groups {
		cloned[i] = slices.Clone(patterns)
	}
	return cloned
}

// The provider retains its state. Freeze a local snapshot before making decisions.
func branchStatus(binding guard.BranchBindingLookup, repo, branch string) (guard.BranchWorktreeStatus, error) {
	if binding != nil {
		status, err := binding.ResolveChildWorktree(repo, branch)
		if err == nil && status != nil && validBoundWorktree(repo, *status) {
			result := *status
			result.Protect = slices.Clone(status.Protect)
			result.AllowedScope = slices.Clone(status.AllowedScope)
			result.ActiveDelegationScopes = cloneScopes(status.ActiveDelegationScopes)
			result.ActiveWorkerScopes = cloneScopes(status.ActiveWorkerScopes)
			return result, nil
		}
	}
	return guard.BranchWorktreeStatus{}, errors.New("Branch has no verifiable worktree binding.")
}

type inactiveDelegation struct{}

func (inactiveDelegation) Error() string {
	return "Deputy delegation is no longer active at this generation."
}
func (inactiveDelegation) Unwrap() error { return os.ErrPermission }

func deputyStatus(binding guard.BranchBindingLookup, lock guard.SubagentLock) (guard.BranchWorktreeStatus, error) {
	status, err := branchStatus(binding, lock.Repo, lock.Branch)
	if err != nil {
		return guard.BranchWorktreeStatus{}, err
	}
	parent, err := vocab.ParseBranchRef(lock.ParentBranch, false, "vocab")
	if err != nil {
		return guard.BranchWorktreeStatus{}, err
	}
	if !status.Registered || status.DelegationID != lock.DelegationID || status.DelegationParentRef != string(parent) {
		return guard.BranchWorktreeStatus{}, errors.New("Deputy lock differs from the registered delegation.")
	}
	if status.DelegationState != "ACTIVE" || status.DelegationGeneration != lock.Generation {
		return guard.BranchWorktreeStatus{}, inactiveDelegation{}
	}
	return status, nil
}

func effectiveProtect(lock guard.SubagentLock, status guard.BranchWorktreeStatus) ([]string, error) {
	locked, err := NormalizeProtectedGlobs(lock.Protect)
	if err != nil {
		return nil, err
	}
	current, err := NormalizeProtectedGlobs(status.Protect)
	if err != nil {
		return nil, err
	}
	return NormalizeProtectedGlobs(append(locked, current...))
}

func writeScope(lock guard.SubagentLock, status guard.BranchWorktreeStatus) (BranchWriteScope, error) {
	protect, err := effectiveProtect(lock, status)
	if err != nil {
		return BranchWriteScope{}, err
	}
	allowed, err := pathrules.CompileScope(status.AllowedScope, true)
	if err != nil {
		return BranchWriteScope{}, err
	}
	scope := BranchWriteScope{Role: lock.Role, Protect: protect, Allowed: allowed}
	for _, patterns := range slices.Concat(status.ActiveDelegationScopes, status.ActiveWorkerScopes) {
		group, err := pathrules.CompileScope(patterns, true)
		if err != nil {
			return BranchWriteScope{}, err
		}
		scope.Reserved = append(scope.Reserved, group)
	}
	return scope, nil
}
