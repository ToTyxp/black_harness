package integration

import "testing"

func TestOCCWaitAnyHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCWaitAny")
}
