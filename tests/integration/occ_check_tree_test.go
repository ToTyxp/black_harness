package integration

import "testing"

func TestOCCCandidateTreePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCandidateTreeContract")
}
