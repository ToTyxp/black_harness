package integration

import "testing"

func TestGitScanHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGitScanHandoff")
}
