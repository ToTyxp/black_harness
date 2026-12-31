package integration

import "testing"

func TestRunnerControlPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner", "TestRunnerControl")
}
