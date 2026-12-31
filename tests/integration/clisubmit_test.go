package integration

import "testing"

func TestSubmitContractPort(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestSubmitContract")
}
