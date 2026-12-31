package integration

import "testing"

func TestOCCRecastPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRecastPortContract")
}
