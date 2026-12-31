package integration

import "testing"

func TestGCChildrenContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCReservedChildren")
}
