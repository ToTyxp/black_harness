package integration

import "testing"

func TestOCCReviewPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCReviewPortContract")
}
