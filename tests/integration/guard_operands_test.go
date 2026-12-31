package integration

import "testing"

func TestGuardOperandsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardOperandsHandoff")
}
