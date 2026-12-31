package integration

import "testing"

func TestActiveBranchContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestActiveBranchIdentity")
}
