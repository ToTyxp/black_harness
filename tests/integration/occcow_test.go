package integration

import "testing"

func TestCowPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCowFrozenRefs")
}
