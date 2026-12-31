package integration

import "testing"

func TestTurnEventsPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/turn", "TestTurnEvents")
}
