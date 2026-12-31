package integration

import "testing"

func TestGCLockContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCShardedBindings")
}
