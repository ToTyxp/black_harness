package integration

import "testing"

func TestOCCRunJobHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRunJob")
}
