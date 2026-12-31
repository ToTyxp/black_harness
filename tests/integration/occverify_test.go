package integration

import "testing"

func TestVerificationHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestVerificationContract")
}
