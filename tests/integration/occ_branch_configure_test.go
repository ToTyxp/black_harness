package integration

import "testing"

func TestBranchConfigureContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestConfigureRecoveryBoundary")
}
