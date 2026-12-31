package integration

import "testing"

func TestMergedChangesContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestMergedPythonBlobs")
}
