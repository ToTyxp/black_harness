package integration

import "testing"

func TestOCCCheckoutPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCheckoutContract")
}
