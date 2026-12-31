package integration

import "testing"

func TestOCCLeaseProjectionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLeaseProjection")
}
