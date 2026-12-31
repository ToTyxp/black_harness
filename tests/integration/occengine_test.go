package integration

import "testing"

func TestOCCEngineWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCEngineContract")
}
