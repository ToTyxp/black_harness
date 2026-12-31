package integration

import "testing"

func TestRestoreGroupContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestReconcileLanding")
}
