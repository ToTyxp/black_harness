package integration

import "testing"

func TestOCCGitPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCGitContract")
}
