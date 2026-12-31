package integration

import "testing"

func TestGCArchiveContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCArchiveRechecks")
}
