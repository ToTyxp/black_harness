package integration

import "testing"

func TestOCCLeaseIndexHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLeaseIndex")
}
