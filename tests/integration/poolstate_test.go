package integration

import "testing"

func TestObserverProjection(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/daemon", "TestObserverProjection")
}
