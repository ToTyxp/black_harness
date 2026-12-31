package integration

import "testing"

func TestInheritedGroupLock(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/apphold", "TestInheritedGroupLock")
}
