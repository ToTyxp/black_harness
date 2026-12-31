package integration

import "testing"

func TestLandContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestPublishStagedBranch")
}
