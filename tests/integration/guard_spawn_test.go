package integration

import "testing"

func TestGuardSpawnHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardSpawnHandoff")
}
