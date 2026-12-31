package integration

import "testing"

func TestOCCBindingWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBindingContract")
}
