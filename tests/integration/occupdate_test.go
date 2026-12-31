package integration

import "testing"

func TestOCCUpdateWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCUpdateContract")
}
