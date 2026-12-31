package integration

import "testing"

func TestOCCBlobPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCBlobContract")
}
