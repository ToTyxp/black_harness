package integration

import "testing"

func TestOCCBatchWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBatchContract")
}
