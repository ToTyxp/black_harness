package integration

import "testing"

func TestThreadSettingsPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/settings", "TestThreadSettings")
}
