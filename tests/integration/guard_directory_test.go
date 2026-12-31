package integration

import "testing"

func TestGuardDirectoryHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardDirectoryHandoff")
}
