package integration

import "testing"

func TestOCCChildGateContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCChildGateContract")
}
