package integration

import "testing"

func TestOCCPoolLostHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCPoolLost")
}
