package integration

import "testing"

func TestTurnCallbacks(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestTurnCallbacks")
}
