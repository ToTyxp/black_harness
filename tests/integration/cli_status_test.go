package integration

import "testing"

func TestCLIStatusHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestCLIStatusContract")
}
