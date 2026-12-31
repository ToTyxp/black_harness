package worktree_occ

import "bbx-go/contracts/ports/worktree"

func (e *WorktreeOccEngine) VerifiedDelivery(repo string, snapshot worktree.BranchInstanceSnapshot, verifiedSHA string) (*worktree.BranchReviewRecord, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	return VerifiedDelivery(repo, state, snapshot, verifiedSHA)
}
