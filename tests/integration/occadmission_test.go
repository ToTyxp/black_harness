package integration

import "testing"

func TestOCCAdmissionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCAdmission")
}
