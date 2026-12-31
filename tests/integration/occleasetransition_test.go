package integration

import "testing"

func TestOCCLeaseTransitionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLeaseTransition")
}
