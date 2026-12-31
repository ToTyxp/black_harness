package integration

import "testing"

func TestOCCLatestReviewWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLatestReviewContract")
}
