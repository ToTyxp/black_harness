package integration

import "testing"

func TestRunnerStatusPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner", "TestRunnerStatus")
}
