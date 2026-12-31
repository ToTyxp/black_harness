package integration

import "testing"

func TestImportContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestInterruptedImportProof")
}
