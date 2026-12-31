package integration

import "testing"

func TestRunnerHomeHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/home", "TestRunnerHomeHandoff")
}
