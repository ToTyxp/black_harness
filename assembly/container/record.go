// Package container binds BBX ports to their runtime implementations.
package container

import (
	binding "bbx-go/assembly/ledger"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

// Preflight evidence is mandatory before a turn. A diagnostic emitted after a
// decision must never replace that decision with a ledger failure.
func SafeAppendEvent(log ledger.FactLedgerPort, event ledger.FactEventInput) (string, error) {
	id, err := log.AppendEvent(event)
	if err != nil && event.Action != "turn_preflight" {
		return "", nil
	}
	return string(id), err
}

func SafeAppendEvents(log ledger.FactLedgerPort, events []ledger.FactEventInput) []vocab.EventID {
	ids, err := log.AppendEvents(events)
	if err != nil {
		return []vocab.EventID{}
	}
	return ids
}

func RecordRejection(code string) string {
	return RecordRejectionAt(binding.New(runtimeenv.ResolveLogDir(nil)), code, "", false, 2)
}

func RecordRejectionAt(log ledger.FactLedgerPort, code, repo string, budget bool, exitCode int) string {
	event := ledger.NewFactEventInput("bbx_cli", "cli_rejected", exitCode)
	event.IsAnomaly = true
	event.AnomalyType = "TOOL_EXEC_ERROR"
	if budget {
		event.Action = "budget_rejected"
		event.AnomalyType = "BUDGET_REJECTED"
	}
	event.Repo = repo
	event.RawDiag = code
	id, _ := SafeAppendEvent(log, event)
	return id
}
