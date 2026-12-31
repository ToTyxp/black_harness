package integration

import "testing"

func TestOCCAbortReverifyHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCAbortReverify")
}
