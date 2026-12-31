package integration

import "testing"

func TestOCCLandPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLandPortContract")
}
