package integration

import "testing"

func TestDispatchDeadline(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestDispatchDeadline")
}
