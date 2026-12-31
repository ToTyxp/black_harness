package integration

import "testing"

func TestOCCJournalGitProof(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestRecordedMergeAncestry")
}
