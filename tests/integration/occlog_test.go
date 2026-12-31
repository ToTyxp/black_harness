package integration

import "testing"

func TestVerifyLogHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestVerifyLogContract")
}
