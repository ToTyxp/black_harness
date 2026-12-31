package worktree_occ

import "bbx-go/contracts/ports/worktree"

func (e *WorktreeOccEngine) OpenBranchReview(repo, branch string) (worktree.BranchReviewSnapshot, func() error, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.BranchReviewSnapshot{}, nil, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return worktree.BranchReviewSnapshot{}, nil, err
	}
	return OpenBranchReview(repo, state, target, e.ConfigDir)
}

func (e *WorktreeOccEngine) CommitBranchReview(repo string, review worktree.BranchReviewSnapshot, report map[string]any, opts worktree.CommitBranchReviewOptions) (worktree.BranchReviewRecord, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.BranchReviewRecord{}, err
	}
	return CommitBranchReview(repo, state, review, report, opts, e.WriteUserOutput)
}
