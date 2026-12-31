package integration

import "testing"

func TestOCCRoundLeaseContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRoundLeaseContract")
}
