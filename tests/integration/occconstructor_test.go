package integration

import "testing"

func TestOCCConstructorWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCConstructorContract")
}
