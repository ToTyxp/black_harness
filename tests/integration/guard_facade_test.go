package integration

import "testing"

func TestGuardFacadeHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardFacadeHandoff")
}
