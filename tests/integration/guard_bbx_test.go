package integration

import "testing"

func TestGuardBBXHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardBBXHandoff")
}
