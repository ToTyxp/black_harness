package integration

import "testing"

func TestOCCDelegateOpenWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegateOpenContract")
}
