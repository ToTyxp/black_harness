package integration

import "testing"

func TestGuardLeaseHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardLeaseHandoff")
}
