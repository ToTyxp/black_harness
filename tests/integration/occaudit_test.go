package integration

import "testing"

func TestCandidateAuditContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCandidateAuditRejections")
}
