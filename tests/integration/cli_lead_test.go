package integration

import "testing"

func TestCLILeadHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/cli", "TestCLILeadContract")
}
