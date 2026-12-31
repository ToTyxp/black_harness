package integration

import "testing"

func TestOCCSnapshotPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCSnapshotContract")
}
