package integration

import "testing"

func TestGCPlanContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCPlanDrift")
}
