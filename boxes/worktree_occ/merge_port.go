package worktree_occ

import "bbx-go/contracts/ports/worktree"

func (e *WorktreeOccEngine) MergeMain(repo, branch, verifiedSHA string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.MergeReceipt{}, err
	}
	return Merge(repo, state, branch, verifiedSHA, cleanup, confirm)
}

func (e *WorktreeOccEngine) MergeBranch(repo, branch, verifiedSHA string, cleanup bool) (worktree.MergeReceipt, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.MergeReceipt{}, err
	}
	return MergeBranch(repo, state, branch, verifiedSHA, cleanup)
}

func (e *WorktreeOccEngine) TakeoverDelegation(repo, branch, draftSHA string) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	return Takeover(repo, state, branch, draftSHA)
}
