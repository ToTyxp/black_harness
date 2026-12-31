package integration

import "testing"

func TestFixedRunPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/turn", "TestFixedRun")
}
