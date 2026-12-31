package integration

import "testing"

func TestCLIGCHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestCLIGCContract")
}
