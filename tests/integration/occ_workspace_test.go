package integration

import "testing"

func TestOCCWorkspacePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCWorkspaceContract")
}
