package integration

import "testing"

func TestOCCCampReleaseHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCampRelease")
}
