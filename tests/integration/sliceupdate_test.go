package integration

import "testing"

func TestSliceUpdateContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestSliceUpdateHandoff")
}
