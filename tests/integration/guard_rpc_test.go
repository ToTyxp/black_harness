package integration

import "testing"

func TestGuardRPCHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardRPCHandoff")
}
