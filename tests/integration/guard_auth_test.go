package integration

import "testing"

func TestGuardAuthHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardAuthHandoff")
}
