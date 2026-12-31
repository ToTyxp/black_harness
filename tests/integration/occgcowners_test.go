package integration

import "testing"

func TestGCOwnerContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCTargetOwnership")
}
