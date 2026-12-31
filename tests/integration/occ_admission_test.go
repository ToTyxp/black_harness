package integration

import "testing"

func TestOCCAdmissionContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestOCCAdmissionContract")
}
