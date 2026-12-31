package integration

import "testing"

func TestOCCRecordsWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRecordsContract")
}
