package integration

import "testing"

func TestGuardTurnHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardTurnHandoff")
}
