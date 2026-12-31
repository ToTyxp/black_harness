package integration

import "testing"

func TestOCCFinishMergeHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCFinishMerge")
}
