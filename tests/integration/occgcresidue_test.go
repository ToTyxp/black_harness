package integration

import "testing"

func TestGCIndexContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCResidueDirectories")
}
