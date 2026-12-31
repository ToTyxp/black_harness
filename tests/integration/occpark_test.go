package integration

import "testing"

func TestOCCParkLostHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCParkLost")
}
