package integration

import "testing"

func TestOCCRoundsContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRoundsContract")
}
