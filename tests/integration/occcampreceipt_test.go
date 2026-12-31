package integration

import "testing"

func TestOCCCampReceiptHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCampReceipt")
}
