package integration

import "testing"

func TestOCCHookPathPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ/hooks", "TestOCCHookPathContract")
}
