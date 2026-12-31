package integration

import "testing"

func TestOCCGitHookPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cmd/bbx-git-hook", "TestOCCGitHookContract")
}
