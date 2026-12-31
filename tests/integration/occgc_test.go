package integration

import "testing"

func TestCollectContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestCollectTargeted")
}
