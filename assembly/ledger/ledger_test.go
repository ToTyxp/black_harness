package ledger

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	port "bbx-go/contracts/ports/ledger"
)

func TestLedgerBindingContract(t *testing.T) {
	var fixture struct {
		Cases []struct {
			Operation, Workspace  string
			Created, Known, Found bool
			Total, Scoped         int
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/ledgerbinding.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("binding fixture: %v", err)
	}
	logs := filepath.Join(t.TempDir(), "logs")
	for i, c := range fixture.Cases {
		l := New(logs)
		switch c.Operation {
		case "read_empty":
			if _, err := os.Stat(logs); (!os.IsNotExist(err)) != c.Created {
				t.Fatalf("unexpected log creation: %v", err)
			}
		case "append":
			ref := "reservation:" + c.Workspace
			known, err := l.HasPreflightEvent(ref)
			if err != nil || known != c.Known {
				t.Fatalf("known %v at %d: %v", known, i, err)
			}
			e := port.NewFactEventInput("codex_runner", "turn_preflight", 0)
			e.Workspace = c.Workspace
			e.PreflightEventID = &ref
			id, err := l.AppendEvent(e)
			if err != nil {
				t.Fatal(err)
			}
			l = New(logs)
			found, err := l.HasPreflightEvent(string(id))
			if err != nil || found != c.Found {
				t.Fatalf("receipt lookup %v at %d: %v", found, i, err)
			}
			scoped, err := l.SummarizeRecent(c.Workspace, port.DefaultSummaryLimit)
			if err != nil || scoped.TotalEvents != c.Scoped {
				t.Fatalf("workspace summary %#v at %d: %v", scoped, i, err)
			}
		default:
			t.Fatalf("unexpected operation %q", c.Operation)
		}
		summary, err := l.SummarizeRecent("", port.DefaultSummaryLimit)
		if err != nil || summary.TotalEvents != c.Total {
			t.Fatalf("summary %#v at %d: %v", summary, i, err)
		}
	}
}
