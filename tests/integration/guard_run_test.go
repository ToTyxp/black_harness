package integration

import "testing"

func TestGuardRunHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardRunHandoff")
}
