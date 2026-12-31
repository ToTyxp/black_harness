package integration

import "testing"

func TestAttemptReceiptOrdering(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestAttemptReceiptOrdering")
}
