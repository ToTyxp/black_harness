package integration

import "testing"

func TestGuardBindingsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardBindingsHandoff")
}
