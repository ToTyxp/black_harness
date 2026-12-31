package integration

import "testing"

func TestGuardCodexToolsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardCodexToolsHandoff")
}
