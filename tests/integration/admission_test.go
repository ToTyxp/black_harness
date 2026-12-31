package integration

import "testing"

func TestPoolPressure(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestPoolPressure")
}
