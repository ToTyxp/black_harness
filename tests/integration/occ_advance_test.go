package integration

import "testing"

func TestOCCAdvancePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCAdvanceContract")
}
