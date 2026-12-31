package integration

import "testing"

func TestOCCRoundPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRoundPortContract")
}
