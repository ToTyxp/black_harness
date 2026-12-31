package integration

import "testing"

func TestOCCDelegationPlanHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDelegationPlan")
}
