package container_test

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
)

type workerEventLog struct {
	ledger.FactLedgerPort
	rows []ledger.FactEventInput
	err  error
}

func (log *workerEventLog) AppendEvent(e ledger.FactEventInput) (vocab.EventID, error) {
	if log.err != nil {
		return "", log.err
	}
	log.rows = append(log.rows, e)
	return "recorded", nil
}

func workerCases[T any](t *testing.T, id string) []T {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + id + ".json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []T
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing frozen worker cases")
	}
	return fixture.Cases
}

func TestWorkerAuditContract(t *testing.T) {
	type sample struct {
		Name, Operation, Repo string
		Result                map[string]any
		Event                 *ledger.FactEventInput
	}
	for _, tc := range workerCases[sample](t, "worker_audit") {
		log := &workerEventLog{}
		switch tc.Operation {
		case "repo":
			container.RecordRepoRegistration(log, tc.Repo)
		case "worker":
			container.RecordWorkerAudit(log, tc.Repo, tc.Result)
		default:
			t.Fatal(tc.Operation)
		}
		if tc.Event == nil {
			if len(log.rows) != 0 {
				t.Errorf("%s should not emit %+v", tc.Name, log.rows)
			}
		} else if len(log.rows) != 1 || !reflect.DeepEqual(log.rows[0], *tc.Event) {
			t.Errorf("%s emitted %+v, want %+v", tc.Name, log.rows, *tc.Event)
		}
	}
}
