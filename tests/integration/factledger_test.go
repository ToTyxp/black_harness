package integration

import "testing"

func TestFactLedgerPortHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/fact_ledger", "TestFactLedgerPortHandoff")
}
