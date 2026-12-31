package integration

import "testing"

func TestTurnOutputPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/turn", "TestTurnOutput")
}
