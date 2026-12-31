package integration

import "testing"

func TestGuardShellHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardShellHandoff")
}
