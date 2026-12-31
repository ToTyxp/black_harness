package integration

import "testing"

func TestTurnSandboxHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestTurnSandboxHandoff")
}
