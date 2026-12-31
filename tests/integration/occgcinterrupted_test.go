package integration

import "testing"

func TestGCInterruptedPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCRejectedAttempt")
}
