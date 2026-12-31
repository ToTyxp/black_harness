package integration

import "testing"

func TestDetachTransfersPendingRequests(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/detach", "TestDetachTransfersPendingRequests")
}
