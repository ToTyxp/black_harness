package integration

import "testing"

func TestGuardFilesHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardFilesHandoff")
}
