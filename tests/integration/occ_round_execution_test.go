package integration

import "testing"

func TestOCCRoundExecutionContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRoundExecutionContract")
}
