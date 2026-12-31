package integration

import "testing"

func TestGCSealedDelegationContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCImmutableBinding")
}
