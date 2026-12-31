package integration

import "testing"

func TestGuardEditHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardEditHandoff")
}
