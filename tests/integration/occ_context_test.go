package integration

import "testing"

func TestOCCContextContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCContextContract")
}
