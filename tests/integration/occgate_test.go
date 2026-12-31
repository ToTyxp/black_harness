package integration

import "testing"

func TestGateAdmission(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGateRuntimeContract")
}
