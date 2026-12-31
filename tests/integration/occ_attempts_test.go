package integration

import "testing"

func TestOCCAttemptsContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCAttemptsContract")
}
