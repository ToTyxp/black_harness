package integration

import "testing"

func TestGuardScopeHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardScopeHandoff")
}
