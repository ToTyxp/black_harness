package integration

import "testing"

func TestOCCRunStatusWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRunStatusContract")
}
