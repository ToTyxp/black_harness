package integration

import "testing"

func TestMergeScopeContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestDelegatedMergeClaim")
}
