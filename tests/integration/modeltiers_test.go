package integration

import "testing"

func TestModelTiersHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/modeltiers", "TestModelTiersHandoff")
}
