package integration

import "testing"

func TestOCCDelegateRevokeWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegateRevokeContract")
}
