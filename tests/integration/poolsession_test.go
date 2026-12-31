package integration

import "testing"

func TestPoolControlIsolation(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestPoolControlIsolation")
}
