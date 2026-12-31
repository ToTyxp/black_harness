package integration

import "testing"

func TestGuardConfirmationHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardConfirmationHandoff")
}
