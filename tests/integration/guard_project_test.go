package integration

import "testing"

func TestGuardProjectHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardProjectHandoff")
}
