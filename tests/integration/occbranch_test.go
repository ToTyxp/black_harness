package integration

import "testing"

func TestOCCBranchWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBranchContract")
}
