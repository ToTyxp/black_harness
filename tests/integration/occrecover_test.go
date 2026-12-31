package integration

import "testing"

func TestLeaseRecoveryHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestAbsorbPartialRecovery")
}
