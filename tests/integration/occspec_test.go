package integration

import "testing"

func TestOCCSpecWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCSpecContract")
}
