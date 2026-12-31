package integration

import "testing"

func TestGuardInspectionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardInspectionHandoff")
}
