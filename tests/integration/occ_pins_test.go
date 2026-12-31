package integration

import "testing"

func TestOCCPinsPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCPinsContract")
}
