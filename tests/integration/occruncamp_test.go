package integration

import "testing"

func TestOCCRunCampHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRunCamp")
}
