package integration

import "testing"

func TestOCCRunsWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRunsContract")
}
