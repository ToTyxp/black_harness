package integration

import "testing"

func TestOCCChildPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCChildContract")
}
