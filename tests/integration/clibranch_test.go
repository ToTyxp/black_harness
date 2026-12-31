package integration

import "testing"

func TestBranchHandlerContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestBranchHandlerHandoff")
}
