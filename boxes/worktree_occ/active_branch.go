package worktree_occ

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func instanceSealed(repo string, state *State, snap worktree.BranchInstanceSnapshot, checkPending bool) (bool, error) {
	if snap.MergedVerifiedSHA != nil {
		return true, nil
	}
	if !checkPending {
		return false, nil
	}
	pending, err := IncludedPendingMerges(repo, state, []string{string(snap.TargetRef)}, nil)
	for _, merge := range pending {
		if merge.Record["instance_id"] == snap.InstanceID {
			return true, nil
		}
	}
	return false, err
}

func unsealedBranch(repo string, state *State, target string, checkPending bool) (worktree.BranchInstanceSnapshot, error) {
	var empty worktree.BranchInstanceSnapshot
	snap, err := LoadBranchSnapshot(state, target)
	if err != nil {
		return empty, err
	}
	if snap == nil {
		return empty, vocab.NewError("child", "CHILD_WORKTREE_REQUIRED", target)
	}
	sealed, err := instanceSealed(repo, state, *snap, checkPending)
	if err != nil {
		return empty, err
	}
	if sealed {
		return empty, vocab.NewError("child", "BRANCH_INSTANCE_SEALED", target)
	}
	return *snap, nil
}

// CheckActiveBranch assumes its caller has already recovered pending merges.
// It does not acquire the policy lock again.
func CheckActiveBranch(repo string, state *State, target string) (worktree.BranchInstanceSnapshot, error) {
	var empty worktree.BranchInstanceSnapshot
	snap, err := unsealedBranch(repo, state, target, false)
	if err != nil {
		return empty, err
	}
	if _, err := RequireActiveBranch(state, target, nil, nil); err != nil {
		return empty, err
	}
	tip, err := RefOID(repo, target)
	var checkout string
	if err == nil && tip != "" {
		checkout, err = RegisteredChild(repo, state, target)
	}
	if err != nil {
		return empty, err
	}
	if checkout == "" {
		return empty, vocab.NewError("child", "CHILD_WORKTREE_REQUIRED", target)
	}
	return snap, nil
}

func resolveCoordinator(state *State, previous *worktree.BranchInstanceSnapshot, base string, requested *string, reset bool) (string, error) {
	var parent *worktree.BranchInstanceSnapshot
	if base != vocab.MainRef {
		var err error
		parent, err = LoadBranchSnapshot(state, base)
		if err != nil {
			return "", err
		}
	}
	name := worktree.DefaultCoordinator
	switch {
	case requested != nil:
		name = *requested
	case parent != nil && (previous == nil || reset):
		name = parent.Coordinator
	case previous != nil:
		name = previous.Coordinator
	}
	switch {
	case !slices.Contains(worktree.BranchCoordinators(), name):
		return "", vocab.NewError("child", "BAD_COORDINATOR", name)
	case previous != nil && !reset && name != previous.Coordinator:
		return "", vocab.NewError("child", "COORDINATOR_IMMUTABLE", string(previous.TargetRef))
	case parent != nil && parent.Coordinator != name:
		return "", vocab.NewError("child", "COORDINATOR_MISMATCH", base)
	case name == "codex" && base != vocab.MainRef && parent == nil:
		return "", vocab.NewError("child", "CHILD_WORKTREE_REQUIRED", base)
	}
	return name, nil
}

func checkBaseChain(repo string, state *State, target, base string) error {
	seen := map[string]bool{strings.ToLower(target): true}
	for {
		if !vocab.IsOrdinaryBranch(base) {
			return vocab.NewError("child", "DELEGATION_DEPTH_EXCEEDED", base)
		}
		key := strings.ToLower(base)
		if seen[key] {
			return vocab.NewError("child", "BASE_BRANCH_CYCLE", base)
		}
		tip, err := RefOID(repo, base)
		if err != nil {
			return err
		}
		if tip == "" {
			code := "BASE_BRANCH_MISSING"
			if base == vocab.MainRef {
				code = "MAIN_BRANCH_MISSING"
			}
			return vocab.NewError("child", code, base)
		}
		if base == vocab.MainRef {
			return nil
		}
		seen[key] = true
		parent, err := LoadBranchSnapshot(state, base)
		if err != nil || parent == nil {
			return err
		}
		sealed, err := instanceSealed(repo, state, *parent, true)
		if err != nil {
			return err
		}
		if sealed {
			return vocab.NewError("child", "BASE_BRANCH_SEALED", base)
		}
		base = parent.Contract.BaseRef
	}
}

func ordinaryContract(target string, c worktree.BranchContract) (worktree.BranchContract, error) {
	if err := ValidateContract(c); err != nil {
		return c, vocab.NewError("child", "BAD_BRANCH_CONTRACT", err.Error())
	}
	protect, err := pathrules.ScopePatterns(c.Protect)
	if err != nil {
		return c, vocab.NewError("child", "BAD_BRANCH_CONTRACT", err.Error())
	}
	if !vocab.IsOrdinaryBranch(target) || (c.DelegationID != nil && *c.DelegationID != "") || c.DelegationDepth != 0 || len(c.AllowedScope) > 0 {
		return c, vocab.NewError("child", "DELEGATION_MANAGED", target)
	}
	c.Protect = make([]string, 0, len(protect))
	for _, pattern := range protect {
		if !slices.Contains(c.Protect, pattern) {
			c.Protect = append(c.Protect, pattern)
		}
	}
	return c, nil
}
