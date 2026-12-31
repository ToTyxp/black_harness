package integration

import "testing"

func TestTurnRouteContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/appserver", "TestTurnRouteContract")
}
