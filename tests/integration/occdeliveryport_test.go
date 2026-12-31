package integration

import "testing"

func TestOCCDeliveryPortWire(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCDeliveryPortContract")
}
