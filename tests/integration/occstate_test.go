package integration

import "testing"

func TestOCCStateWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCStateContract")
}
