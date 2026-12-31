package container

import (
	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"
)

type recorder struct {
	ledger.FactLedgerPort
	wrote   ledger.FactEventInput
	failure error
}

func (r *recorder) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	if r.failure != nil {
		return "", r.failure
	}
	r.wrote = event
	return "frozen-event", nil
}
func (r *recorder) AppendEvents(events []ledger.FactEventInput) ([]vocab.EventID, error) {
	return []vocab.EventID{"one", "two"}, r.failure
}
func TestRejectionContract(t *testing.T) {
	var doc struct {
		Cases []struct {
			Code, Repo string
			Budget     bool
			ExitCode   int    `json:"exit_code"`
			ID         string `json:"event_id"`
			Event      ledger.FactEventInput
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/record.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &doc); err != nil || len(doc.Cases) != 2 {
		t.Fatal(err, len(doc.Cases))
	}
	r := new(recorder)
	for _, tc := range doc.Cases {
		id := RecordRejectionAt(r, tc.Code, tc.Repo, tc.Budget, tc.ExitCode)
		if id != tc.ID || !reflect.DeepEqual(tc.Event, r.wrote) {
			t.Fatalf("event %q: %#v, want %#v", id, r.wrote, tc.Event)
		}
	}
	t.Setenv("BBX_LOG_DIR", t.TempDir())
	if RecordRejection("BAD_INPUT") == "" {
		t.Fatal("missing rejection evidence")
	}
}
func TestMandatoryAndDiagnosticWrites(t *testing.T) {
	r := new(recorder)
	rows := []ledger.FactEventInput{{Action: "turn_preflight"}, {Action: "turn_failed"}}
	if got := SafeAppendEvents(r, rows); !reflect.DeepEqual(got, []vocab.EventID{"one", "two"}) {
		t.Fatal(got)
	}
	r.failure = errors.New("write failed")
	if id, err := SafeAppendEvent(r, rows[0]); id != "" || !errors.Is(err, r.failure) {
		t.Fatal(id, err)
	}
	if id, err := SafeAppendEvent(r, rows[1]); id != "" || err != nil {
		t.Fatal(id, err)
	}
	if ids := SafeAppendEvents(r, rows); len(ids) != 0 {
		t.Fatal(ids)
	}
}
