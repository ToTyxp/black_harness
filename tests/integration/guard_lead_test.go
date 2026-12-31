package integration

import "testing"

func TestGuardLeadHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardLeadHandoff")
}
