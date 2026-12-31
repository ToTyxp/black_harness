package integration

import "testing"

func TestGuardChainHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardChainHandoff")
}
