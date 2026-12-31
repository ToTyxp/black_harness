package integration

import "testing"

func TestDiagnosticCowPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestDiagnosticCowContract")
}
