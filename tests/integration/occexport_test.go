package integration

import "testing"

func TestCandidateExportContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCandidateExportIsolation")
}
