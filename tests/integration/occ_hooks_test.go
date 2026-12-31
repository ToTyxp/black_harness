package integration

import "testing"

func TestOCCHooksPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ/hooks", "TestOCCHooksContract")
}
