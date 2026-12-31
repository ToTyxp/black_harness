package integration

import "testing"

func TestGitMergeContextHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGitMergeContextHandoff")
}
