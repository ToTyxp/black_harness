package integration

import "testing"

func TestOCCDelegateScopeHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegateScope")
}
