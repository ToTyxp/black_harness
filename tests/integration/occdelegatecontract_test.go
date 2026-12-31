package integration

import "testing"

func TestOCCDelegationContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegationContract")
}
