package integration

import "testing"

func TestGuardCommandListsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardCommandListsHandoff")
}
