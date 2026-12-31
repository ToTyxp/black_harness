package integration

import "testing"

func TestGuardBranchHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardBranchHandoff")
}
