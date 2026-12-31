package integration

import "testing"

func TestBranchGitHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestBranchGitHandoff")
}
