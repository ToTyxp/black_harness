package integration

import "testing"

func TestRevokeGrantedAttempt(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestRevokeGrantedAttempt")
}
