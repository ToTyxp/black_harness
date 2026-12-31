package integration

import "testing"

func TestCandidatePinsContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCandidateOwnerBinding")
}
