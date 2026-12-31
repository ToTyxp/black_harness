package integration

import "testing"

func TestOCCLeaseOwnerHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLeaseOwner")
}
