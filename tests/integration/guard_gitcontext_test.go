package integration

import "testing"

func TestGitContextHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGitContextHandoff")
}
