package integration

import "testing"

func TestGuardPreflightHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardPreflightHandoff")
}
