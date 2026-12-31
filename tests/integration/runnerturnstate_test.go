package integration

import "testing"

func TestTurnStatePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/turn", "TestTurnState")
}
