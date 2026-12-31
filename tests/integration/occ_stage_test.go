package integration

import "testing"

func TestStageReceiptContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestStagePublication")
}
