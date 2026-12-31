package worktree_occ

import (
	"fmt"
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) ListDelegations(repo, branch string) ([]worktree.DelegationLease, error) {
	_, s, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return nil, err
	}
	return ForParent(s, target)
}

func inheritedLimit[T any](override, parent *T) *T {
	if override == nil {
		return parent
	}
	return override
}

func exceedsParentLimits(child, parent worktree.BranchContract) bool {
	return parent.DeadlineTS != nil && child.DeadlineTS != nil && *child.DeadlineTS > *parent.DeadlineTS ||
		parent.MaxParallel != nil && child.MaxParallel != nil && child.MaxParallel.Compare(*parent.MaxParallel) > 0
}

func delegationContract(parent worktree.BranchInstanceSnapshot, key string, scope, protect []string, opts worktree.OpenDelegationOptions) (worktree.BranchContract, error) {
	inherited := parent.Contract
	combined, err := delegationPatterns(slices.Concat(inherited.Protect, protect), "BAD_BRANCH_CONTRACT")
	if err != nil {
		return worktree.BranchContract{}, err
	}
	contract := worktree.BranchContract{
		BaseRef: string(parent.TargetRef), DelegationID: &key, DelegationDepth: 1, AllowedScope: slices.Clone(scope),
		Protect: combined, Gate: opts.Gate, Goal: opts.Goal,
		Plan: inherited.Plan, AgySessionDir: inherited.AgySessionDir, FrozenModel: inherited.FrozenModel,
		MaxAttempts: inheritedLimit(opts.MaxAttempts, inherited.MaxAttempts),
		MaxParallel: inheritedLimit(opts.MaxParallel, inherited.MaxParallel),
		DeadlineTS:  inheritedLimit(opts.DeadlineTS, inherited.DeadlineTS),
		MaxEffort:   inheritedLimit(opts.MaxEffort, inherited.MaxEffort),
	}
	if err := ValidateContract(contract); err != nil {
		return worktree.BranchContract{}, vocab.NewError("delegate", "BAD_BRANCH_CONTRACT", err.Error())
	}
	count := vocab.IntegerOf(worktree.DefaultSliceMaxAttempts)
	if contract.MaxAttempts != nil {
		count = *contract.MaxAttempts
	}
	if err := CheckBudget(inherited, contract.FrozenModel, contract.MaxEffort, count); err != nil {
		return worktree.BranchContract{}, err
	}
	if exceedsParentLimits(contract, inherited) ||
		contract.DeadlineTS != nil && *contract.DeadlineTS <= leaseTime() {
		return worktree.BranchContract{}, vocab.NewError("budget", "BUDGET_REJECTED", "")
	}
	return contract, nil
}

func deputyRef(target, deputy string) (string, error) {
	if !vocab.IsOrdinaryBranch(target) {
		return "", vocab.NewError("delegate", "DELEGATION_DEPTH_EXCEEDED", target)
	}
	if !regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9_-]*$").MatchString(deputy) || !vocab.IsOrdinaryBranch(deputy) {
		return "", vocab.NewError("delegate", "BAD_DEPUTY_ID", "")
	}
	return ChildRef(vocab.ShortBranchName(target) + vocab.DelegationBranchSep + deputy)
}

func (e *WorktreeOccEngine) delegationScope(repo string, opts worktree.OpenDelegationOptions) ([]string, error) {
	scope, err := delegationPatterns(opts.Allow, "INVALID_SCOPE")
	if err != nil {
		return nil, err
	}
	if _, err := pathrules.CompileScope(scope, true); err != nil {
		return nil, vocab.NewError("delegate", "INVALID_SCOPE", err.Error())
	}
	if len(scope) == 0 || blankLeaseField(opts.Goal) {
		return nil, vocab.NewError("delegate", "INVALID_DELEGATION", "")
	}
	if blankLeaseField(opts.Gate) || strings.IndexByte(opts.Gate, 0) >= 0 {
		return nil, vocab.NewError("delegate", "VERIFY_CMD_DISALLOWED", "")
	}
	if e.ValidateVerifyCommand != nil {
		reason, err := e.ValidateVerifyCommand(opts.Gate, repo)
		if err != nil {
			return nil, err
		}
		if reason != nil && *reason != "" {
			return nil, vocab.NewError("delegate", "VERIFY_CMD_DISALLOWED", *reason)
		}
	}
	return scope, nil
}

func deputyHeader(repo, child, parent, key string, protect []string) (string, error) {
	path, err := lockValue(repo)
	if err != nil {
		return "", err
	}
	header := fmt.Sprintf("[SUBAGENT_LOCK role=deputy branch=%s parent=%s delegation=%s gen=1 repo=%s", child, parent, key, path)
	if len(protect) > 0 {
		paths, err := lockValue(strings.Join(protect, ","))
		if err != nil {
			return "", err
		}
		header += " protect=" + paths
	}
	return header + "]", nil
}
