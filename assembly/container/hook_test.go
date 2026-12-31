package container

import (
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
)

type hookAuditLog struct {
	ledger.FactLedgerPort
	entry ledger.FactEventInput
}

func (l *hookAuditLog) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	l.entry = event
	return "sample", nil
}

func TestHookAuditContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/hookaudit.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Branch                                  *string
			SHA, Key, Action, Reason, Rule, Visible string
			Event, Merge                            *ledger.FactEventInput
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("invalid audit fixture %v", err)
	}
	for _, c := range fixture.Cases {
		log := &hookAuditLog{}
		switch {
		case c.Branch != nil:
			if key := MergeReceiptKey("project", *c.Branch, c.SHA); key != c.Key {
				t.Errorf("merge %s got %q want %q", *c.Branch, key, c.Key)
			}
		case c.Event != nil:
			req := guard.HostToolRequest{ToolName: "call", Args: map[string]any{"private": "x"}, Workspace: "repo", ConversationID: "Session", TranscriptPath: "trace"}
			reason, err := RecordHookVerdict(log, req, guard.GuardVerdict{Action: guard.VerdictAction(c.Action), Reason: c.Reason, Rule: c.Rule}, "agy", "denied")
			if err != nil || reason != c.Visible || !reflect.DeepEqual(log.entry, *c.Event) {
				t.Errorf("verdict %q, event %#v, err %v want %#v", reason, log.entry, err, *c.Event)
			}
		case c.Merge != nil:
			event := ledger.NewFactEventInput("runtime_hook", "post_tool_bbx", 0)
			event.ConversationID = "Session"
			old := "old"
			event.PreflightEventID = &old
			err := RecordMergeSession(log, event, strings.Repeat("AB", 20))
			if err != nil || !reflect.DeepEqual(log.entry, *c.Merge) || *event.PreflightEventID != "old" {
				t.Errorf("merge %#v %v want %#v", log.entry, err, *c.Merge)
			}
		default:
			t.Fatal("unknown hook case")
		}
	}
}
