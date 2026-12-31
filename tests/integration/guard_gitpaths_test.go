package integration

import "testing"

func TestBranchGitPathsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestBranchGitPathsHandoff")
}
