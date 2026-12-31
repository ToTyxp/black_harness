package integration

import "testing"

func TestStageProofContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestStagedReferenceRetirement")
}
