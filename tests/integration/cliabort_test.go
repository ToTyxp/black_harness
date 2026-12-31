package integration

import "testing"

func TestAbortContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestAbortContract")
}
