package integration

import "testing"

func TestOCCWorkerContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCWorkerContract")
}
