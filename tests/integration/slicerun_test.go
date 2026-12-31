package integration

import "testing"

func TestSliceRunContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestSliceRunHandoff")
}
