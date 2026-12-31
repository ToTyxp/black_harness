package integration

import "testing"

func TestOCCMergeReceiptPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCMergeReceiptContract")
}
