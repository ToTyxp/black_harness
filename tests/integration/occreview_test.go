package integration

import "testing"

func TestBranchReviewHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestReviewPublication")
}
