package integration

import "testing"

func TestOCCCampHandoffHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCCampHandoff")
}
