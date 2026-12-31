package integration

import "testing"

func TestRunnerGCPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner", "TestRunnerGC")
}
