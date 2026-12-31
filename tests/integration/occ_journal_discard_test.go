package integration

import "testing"

func TestJournalDiscardContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestIncludedPendingRecovery")
}
