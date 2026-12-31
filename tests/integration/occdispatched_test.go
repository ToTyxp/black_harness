package integration

import "testing"

func TestOCCNeverDispatchedHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCNeverDispatched")
}
