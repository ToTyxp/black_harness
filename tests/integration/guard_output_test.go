package integration

import "testing"

func TestGuardOutputHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardOutputHandoff")
}
