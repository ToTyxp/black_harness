package integration

import "testing"

func TestGuardHostHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardHostHandoff")
}
