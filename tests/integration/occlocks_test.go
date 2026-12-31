package integration

import "testing"

func TestOCCLocksContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLocksContract")
}
