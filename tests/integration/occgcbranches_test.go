package integration

import "testing"

func TestGCBranchContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCDiscoveryRecheck")
}
