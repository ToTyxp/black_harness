package integration

import "testing"

func TestGuardGitFlagsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardGitFlagsHandoff")
}
