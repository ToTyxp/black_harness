package integration

import "testing"

func TestAppServerContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/appserver", "TestAppServerContract")
}
