package integration

import "testing"

func TestOCCReplayHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCReplay")
}
