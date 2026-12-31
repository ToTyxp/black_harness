package integration

import "testing"

func TestJournalFinishContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestJournalBranchRecovery")
}
