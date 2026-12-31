package integration

import "testing"

func TestOCCSliceStateWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCSliceStateContract")
}
