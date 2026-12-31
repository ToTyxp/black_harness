package integration

import "testing"

func TestOCCMergePortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCMergePortContract")
}
