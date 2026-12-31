package integration

import "testing"

func TestGitFenceHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGitFenceHandoff")
}
