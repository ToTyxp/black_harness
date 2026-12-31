package integration

import "testing"

func TestOCCEditsContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCEditsContract")
}
