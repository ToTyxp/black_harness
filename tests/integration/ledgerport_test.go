package integration

import (
	"errors"
	"slices"
	"testing"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
)

// The consumer sees an opaque ID and the declared summary, never ledger paths.
type fixedFactPort struct{ rejected error }

func (p fixedFactPort) AppendEvent(e ledger.FactEventInput) (vocab.EventID, error) {
	if !ledger.IsValidAction(e.Action) {
		return "", p.rejected
	}
	return vocab.EventID("id-" + e.Action), nil
}

func (p fixedFactPort) AppendEvents(events []ledger.FactEventInput) ([]vocab.EventID, error) {
	var ids []vocab.EventID
	for _, event := range events {
		id, err := p.AppendEvent(event)
		if err != nil {
			return nil, err
		}
		ids = append(ids, id)
	}
	return ids, nil
}

func (p fixedFactPort) HasPreflightEvent(id string) (bool, error) {
	return id == "id-turn_preflight", nil
}
func (p fixedFactPort) SummarizeRecent(workspace string, limit int) (ledger.LedgerStatsSummary, error) {
	if workspace != "demo" || limit != ledger.DefaultSummaryLimit {
		return ledger.LedgerStatsSummary{}, p.rejected
	}
	return ledger.NewLedgerStatsSummary(2, 0), nil
}

func TestLedgerPortHandoff(t *testing.T) {
	rejected := errors.New("invalid event")
	var port ledger.FactLedgerPort = fixedFactPort{rejected}
	events := []ledger.FactEventInput{
		ledger.NewFactEventInput("codex_runner", "turn_preflight", 0),
		ledger.NewFactEventInput("codex_runner", "turn_complete", 0),
	}
	ids, err := port.AppendEvents(events)
	if err != nil || !slices.Equal(ids, []vocab.EventID{"id-turn_preflight", "id-turn_complete"}) {
		t.Fatalf("IDs %v, err %v", ids, err)
	}
	if ok, err := port.HasPreflightEvent(string(ids[0])); err != nil || !ok {
		t.Fatalf("preflight %v, err %v", ok, err)
	}
	summary, err := port.SummarizeRecent("demo", ledger.DefaultSummaryLimit)
	if err != nil || summary.TotalEvents != 2 || summary.AnomalyCount != 0 {
		t.Fatalf("summary %+v, err %v", summary, err)
	}
	events[1].Action = "unregistered"
	if ids, err := port.AppendEvents(events); !errors.Is(err, rejected) || ids != nil {
		t.Fatalf("rejection lost: %v, %v", ids, err)
	}
}
