package integration

import "testing"

func TestRecastReadyContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestRecastBranchGuards")
}
