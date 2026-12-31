package integration

import "testing"

func TestOCCLeaseRulesHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCLeaseRules")
}
