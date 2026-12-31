package integration

import "testing"

func TestPrivatePoolService(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestPrivatePoolService")
}
