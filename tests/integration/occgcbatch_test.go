package integration

import "testing"

func TestGCBatchContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCBatchOwnership")
}
