// Package ledger binds the runtime log directory to the fact ledger port.
// The caller owns log directory selection and any injected implementation.
package ledger

import (
	"bbx-go/boxes/fact_ledger"
	port "bbx-go/contracts/ports/ledger"
)

func New(logDir string) port.FactLedgerPort {
	return fact_ledger.NewFactLedger(logDir)
}
