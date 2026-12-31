package integration

import "testing"

func TestOCCWaitReceiptWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCWaitReceiptContract")
}
