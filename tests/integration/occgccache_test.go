package integration

import "testing"

func TestGCCacheContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCCowLocks")
}
