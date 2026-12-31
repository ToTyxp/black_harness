package integration

import "testing"

func TestGuardDefaultsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardDefaultsHandoff")
}
