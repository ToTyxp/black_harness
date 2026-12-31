package integration

import "testing"

func TestOCCHistoryPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCHistoryContract")
}
