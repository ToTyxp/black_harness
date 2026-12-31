package integration

import "testing"

func TestOCCCowPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCowPortContract")
}
