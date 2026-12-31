package integration

import "testing"

func TestLiveProtectionContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestReplayAuditedCommit")
}
