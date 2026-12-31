package integration

import "testing"

func TestOCCPublicationLeaseHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCPublicationLease")
}
