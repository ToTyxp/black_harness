package integration

import "testing"

func TestCandidateRetirementContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCandidateWithdrawalEvidence")
}
