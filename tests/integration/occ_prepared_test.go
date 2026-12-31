package integration

import "testing"

func TestPreparedLandingContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestPreparedReferenceJournal")
}
