package integration

import "testing"

func TestThreadBindingPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/turn", "TestThreadBinding")
}
