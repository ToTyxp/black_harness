package integration

import "testing"

func TestAppServerProcessPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/appserver", "TestAppServerProcess")
}
