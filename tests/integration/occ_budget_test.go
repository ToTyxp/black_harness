package integration

import "testing"

func TestOCCBudgetContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBudgetContract")
}
