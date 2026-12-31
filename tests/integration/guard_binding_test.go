package integration

import "testing"

func TestGuardBindingHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardBindingHandoff")
}
