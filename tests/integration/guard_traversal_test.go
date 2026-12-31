package integration

import "testing"

func TestGuardTraversalHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardTraversalHandoff")
}
