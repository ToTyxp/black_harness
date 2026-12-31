package integration

import "testing"

func TestCollectBranchContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestRegistrationRecovery")
}
