package integration

import "testing"

func TestOCCStatusWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCStatusContract")
}
