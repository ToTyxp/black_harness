package integration

import "testing"

func TestCandidateDeltaContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCandidateDeltaRejections")
}
