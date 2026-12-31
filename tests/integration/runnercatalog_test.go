package integration

import "testing"

func TestRunnerCatalogHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/catalog", "TestRunnerCatalogHandoff")
}
