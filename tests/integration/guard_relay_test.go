package integration

import "testing"

func TestGuardRelayHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardRelayHandoff")
}
