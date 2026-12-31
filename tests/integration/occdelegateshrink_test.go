package integration

import "testing"

func TestOCCDelegateShrinkWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegateShrinkContract")
}
