package worktree_occ

import (
	"errors"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func reviewFailure(code, detail string) *vocab.BbxError {
	e := vocab.NewError("review", code, detail)
	if code == "SUBBRANCH_REVIEW_DISALLOWED" {
		e.ExitCode = 2
	}
	return e
}

func directBranchRuns(repo string, state *State, b worktree.BranchInstanceSnapshot, head string) (bool, error) {
	runs, err := BranchRuns(state, string(b.TargetRef))
	if err != nil {
		return false, err
	}
	return landedSinceOpen(repo, runs, b.InstanceID, head)
}

func hasLandingEvidence(value any) bool {
	receipt, _ := value.(map[string]any)
	return len(receipt) > 0 || value == true
}

func landedSinceOpen(repo string, runs map[string]map[string]any, instance, head string) (bool, error) {
	for _, run := range runs {
		if run["instance_id"] != instance {
			continue
		}
		pending, err := PendingLanding(run)
		if err != nil {
			return false, err
		}
		if hasLandingEvidence(run["landed"]) || hasLandingEvidence(run["partial_landed"]) {
			return true, nil
		}
		if oid, _ := pending["landed_oid"].(string); oid != "" {
			if landed, err := OptionalAncestor(repo, oid, head); err != nil || landed {
				return landed, err
			}
		}
	}
	return false, nil
}

func reviewable(b *worktree.BranchInstanceSnapshot, target string) error {
	switch {
	case b.Contract.DelegationID != nil && *b.Contract.DelegationID != "":
		return reviewFailure("DELEGATION_REVIEW_DENIED", target)
	case b.Contract.BaseRef != vocab.MainRef:
		return reviewFailure("SUBBRANCH_REVIEW_DISALLOWED", target)
	case b.MergedVerifiedSHA != nil:
		return reviewFailure("BRANCH_INSTANCE_SEALED", target)
	}
	return nil
}

func beginReview(repo string, state *State, target string) (*worktree.BranchInstanceSnapshot, func(), error) {
	unlock, err := BranchPolicy(repo, state, target, "")
	if err != nil {
		return nil, nil, err
	}
	var b *worktree.BranchInstanceSnapshot
	if err = RequireClear(state, target, "review", nil); err == nil {
		b, err = LoadBranchSnapshot(state, target)
	}
	if err != nil {
		unlock()
		return nil, nil, err
	}
	return b, unlock, nil
}

func lockedReview(repo string, state *State, target string) (r worktree.BranchReviewSnapshot, err error) {
	b, unlock, err := beginReview(repo, state, target)
	if err != nil {
		return r, err
	}
	defer unlock()
	return registeredReview(repo, state, target, b)
}

func registeredReview(repo string, state *State, target string, b *worktree.BranchInstanceSnapshot) (r worktree.BranchReviewSnapshot, err error) {
	child, err := RegisteredChild(repo, state, target)
	if err != nil {
		return r, err
	}
	if b == nil || child == "" {
		return r, reviewFailure("CHILD_WORKTREE_REQUIRED", target)
	}
	if err := recoverReviewLinks(*b); err != nil {
		return r, err
	}
	if err := reviewable(b, target); err != nil {
		return r, err
	}
	return freezeReview(repo, state, *b, child)
}

func freezeReview(repo string, state *State, b worktree.BranchInstanceSnapshot, child string) (r worktree.BranchReviewSnapshot, err error) {
	head, headErr := RefOID(repo, string(b.TargetRef))
	base, baseErr := RefOID(repo, b.Contract.BaseRef)
	if err := errors.Join(headErr, baseErr); err != nil {
		return r, err
	}
	if base == "" {
		return r, reviewFailure("MAIN_BRANCH_MISSING", b.Contract.BaseRef)
	}
	actual, err := Head(child)
	if err != nil {
		return r, err
	}
	if actual != head || head == "" {
		return r, reviewFailure("DIRTY_CHILD_WORKTREE", child)
	}
	clean, err := Clean(child, head, false)
	if err != nil {
		return r, err
	}
	if !clean {
		return r, reviewFailure("DIRTY_CHILD_WORKTREE", child)
	}
	r = worktree.BranchReviewSnapshot{
		Branch: vocab.ShortBranchName(b.TargetRef), TargetRef: b.TargetRef, ChildWT: child,
		InstanceID: b.InstanceID, ContractVersion: b.ContractVersion, Contract: b.Contract,
		HeadSHA: vocab.CommitOID(head), MainBaseSHA: vocab.CommitOID(base), BaseRef: vocab.BranchRef(b.Contract.BaseRef),
		Reviews: b.Reviews, MergedChildren: b.MergedChildren, PlanSHA256: planSHA256(b.Contract.Plan),
	}
	r.HasDirectBranchRuns, err = directBranchRuns(repo, state, b, head)
	return r, err
}

// OpenBranchReview freezes the references under the policy lock, then computes
// evidence in a detached checkout. Its caller must close the returned handle.
func OpenBranchReview(repo string, state *State, target, configDir string) (worktree.BranchReviewSnapshot, func() error, error) {
	r, err := lockedReview(repo, state, target)
	if err != nil {
		return worktree.BranchReviewSnapshot{}, nil, err
	}
	return openFrozenReview(r, configDir)
}

func openFrozenReview(r worktree.BranchReviewSnapshot, config string) (worktree.BranchReviewSnapshot, func() error, error) {
	box, err := CowSandboxAt(r.ChildWT, string(r.HeadSHA), string(r.MainBaseSHA), string(r.BaseRef), config)
	if err != nil {
		return worktree.BranchReviewSnapshot{}, nil, err
	}
	closeReview := func() error { return errors.Join(box.MarkStopped(), box.Close()) }
	r.SandboxCWD = box.Checkout
	if err := collectReviewFacts(&r); err != nil {
		return worktree.BranchReviewSnapshot{}, nil, errors.Join(err, closeReview())
	}
	return r.Frozen(), closeReview, nil
}

func reviewOID(oid string) *vocab.CommitOID {
	if oid == "" {
		return nil
	}
	value := vocab.CommitOID(oid)
	return &value
}

func collectReviewFacts(r *worktree.BranchReviewSnapshot) error {
	g := newReviewGit(r.SandboxCWD)
	head, base := string(r.HeadSHA), string(r.MainBaseSHA)
	revisions := base + "..." + head
	r.DiffStat = strings.TrimSpace(string(g.output("diff", "--no-ext-diff", "--shortstat", revisions)))
	r.ChangedFiles = g.paths(revisions)
	if g.err != nil {
		return g.err
	}
	r.DiffCheck, g.err = reviewDiffCheck(g.repo, revisions)
	r.MergedChildren, r.MergedChildrenChainValid, r.TrunkDirectCommitFiles = g.trunkFacts(r.MergedChildren, base, head, r.ChangedFiles)
	r.MergeBaseSHA = reviewOID(g.uniqueBase(base, head))
	if len(r.Reviews) > 0 {
		last := r.Reviews[len(r.Reviews)-1]
		r.PriorReview = &last.OutPath
		if last.ContractVersion == r.ContractVersion {
			r.BaseRefreshOnly = last.ReviewedSHA == r.HeadSHA && last.BaseRef == r.BaseRef && last.MainBaseSHA != r.MainBaseSHA
			r.PriorReviewedSHA = &last.ReviewedSHA
			r.IncrementalAncestorValid = g.optionalAncestor(string(last.ReviewedSHA), head)
			if r.IncrementalAncestorValid {
				g.incrementalReview(r, last)
			}
		}
	}
	if g.err == nil {
		r.BaseSources, g.err = BaseSources(g.repo, base, r.ChangedFiles)
	}
	r.StartedAt = UTCNow()
	return g.err
}

func (g *reviewGit) incrementalReview(r *worktree.BranchReviewSnapshot, last worktree.BranchReviewRecord) {
	prior, priorBase := string(last.ReviewedSHA), string(last.MainBaseSHA)
	head, base := string(r.HeadSHA), string(r.MainBaseSHA)
	r.PriorMergeBaseSHA = reviewOID(g.uniqueBase(priorBase, prior))
	for _, child := range r.MergedChildren {
		if r.MergedChildrenChainValid && g.optionalAncestor(string(child.ParentAfter), prior) {
			r.PriorCoveredLandings = append(r.PriorCoveredLandings, child.ParentAfter)
		}
	}
	r.ZeroOverlapSyncProven = g.zeroOverlapSync(priorBase, prior, base, head)
	r.IncrementalChangedFiles = g.paths(prior, head)
}
