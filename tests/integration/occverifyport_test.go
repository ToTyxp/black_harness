package integration

import "testing"

func TestOCCVerifyPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCVerifyPortContract")
}
