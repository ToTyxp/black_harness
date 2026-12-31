package integration

import "testing"

func TestCLIProjectionHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestCLIProjectionContract")
}
