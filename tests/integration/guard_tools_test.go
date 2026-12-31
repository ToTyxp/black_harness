package integration

import "testing"

func TestGuardToolsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardToolsHandoff")
}
