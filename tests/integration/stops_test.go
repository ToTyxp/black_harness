package integration

import "testing"

func TestLeaseStopEvidence(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/stops", "TestLeaseStopEvidence")
}
