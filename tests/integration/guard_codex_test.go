package integration

import "testing"

func TestGuardCodexHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardCodexHandoff")
}
