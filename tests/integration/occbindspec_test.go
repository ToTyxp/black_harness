package integration

import "testing"

func TestOCCBindSpecWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBindSpecContract")
}
