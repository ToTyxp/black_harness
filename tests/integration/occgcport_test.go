package integration

import "testing"

func TestOCCGCPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCGCPortContract")
}
