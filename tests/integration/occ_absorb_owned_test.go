package integration

import "testing"

func TestAbsorbOwnedContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestDurableLeaseOwner")
}
