package integration

import "testing"

func TestGroupAttributionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGroupBisectContract")
}
