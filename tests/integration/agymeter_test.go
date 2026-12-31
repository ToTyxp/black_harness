package integration

import "testing"

func TestAGYMeterHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/fact_ledger", "TestAGYMeterHandoff")
}
