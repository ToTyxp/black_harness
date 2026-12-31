package integration

import "testing"

func TestWaitContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestWaitContract")
}
