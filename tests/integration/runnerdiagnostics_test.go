package integration

import "testing"

func TestRunnerDiagnosticsPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/diagnostics", "TestRunnerDiagnostics")
}
