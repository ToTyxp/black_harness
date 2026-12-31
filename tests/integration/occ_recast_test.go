package integration

import "testing"

func TestOCCRecastContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRecastContract")
}
