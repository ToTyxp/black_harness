package integration

import "testing"

func TestOCCRoundRulesContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRoundRulesContract")
}
