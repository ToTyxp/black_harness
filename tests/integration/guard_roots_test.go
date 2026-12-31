package integration

import "testing"

func TestGuardRootsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardRootsHandoff")
}
