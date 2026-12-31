package integration

import "testing"

func TestOCCDirtyPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDirtyContract")
}
