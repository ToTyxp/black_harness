package integration

import "testing"

func TestOCCPendingLeasesHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCPendingLeases")
}
