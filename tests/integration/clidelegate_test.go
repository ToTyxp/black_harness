package integration

import "testing"

func TestDelegateContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestDelegateContract")
}
