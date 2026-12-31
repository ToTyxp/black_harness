package integration

import "testing"

func TestOCCRepositoryPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCRepositoryContract")
}
