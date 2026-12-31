package integration

import "testing"

func TestMergeContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestMainMergeAndCleanup")
}
