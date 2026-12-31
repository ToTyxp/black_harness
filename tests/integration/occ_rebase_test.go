package integration

import "testing"

func TestOCCRebaseContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRebaseContract")
}
