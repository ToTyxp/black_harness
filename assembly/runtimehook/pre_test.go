package runtimehook

import (
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"reflect"
	"testing"
)

type hookGuard struct {
	guard.SecurityGuardPort
	req     *guard.HostToolRequest
	verdict guard.GuardVerdict
	err     error
}

func (g *hookGuard) EvaluateHostTool(req guard.HostToolRequest, b guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	g.req = &req
	return g.verdict, g.err
}

type hookRecorder struct {
	ledger.FactLedgerPort
	events []ledger.FactEventInput
	err    error
}

func (l *hookRecorder) AppendEvent(e ledger.FactEventInput) (vocab.EventID, error) {
	l.events = append(l.events, e)
	return "receipt", l.err
}

func wireValue(t *testing.T, v any) any {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	got, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	return got
}

func TestPreToolUseContract(t *testing.T) {
	for i, c := range hookCases(t, "hookpre") {
		record := &hookRecorder{}
		g := &hookGuard{verdict: guard.GuardVerdict{Action: guard.VerdictAction(c["guard"].(string)), Rule: "policy"}}
		got, err := HandlePreToolUse(c["raw"].(string), Runtime{Ledger: record, Guard: g})
		if err != nil || !reflect.DeepEqual(got, c["expected"]) || !reflect.DeepEqual(wireValue(t, g.req), c["req"]) {
			t.Errorf("case %d got %#v req %+v err %v want %#v req %#v", i, got, g.req, err, c["expected"], c["req"])
		}
		var audit any
		if len(record.events) == 1 {
			audit = wireValue(t, record.events[0])
		}
		if len(record.events) > 1 || !reflect.DeepEqual(audit, c["audit"]) {
			t.Errorf("case %d unexpected audit %#v", i, audit)
		}
	}
}

func TestPreToolUseFailure(t *testing.T) {
	g := &hookGuard{err: errors.New("guard unavailable")}
	got, err := HandlePreToolUse(`{"toolCall":{"name":"inspect"}}`, Runtime{Guard: g})
	if got != nil || err != g.err {
		t.Fatalf("guard error %v decision %v", err, got)
	}
	if got := canonicalExisting("."); got == "" || got == "." {
		t.Errorf("did not resolve existing workspace: %s", got)
	}
}

func TestHostWorkspaceFallback(t *testing.T) {
	p := map[string]any{"workspacePaths": false, "workspace": "demo"}
	if got, err := workspace(p, false); err != nil || got != "demo" {
		t.Fatalf("lenient workspace %q %v", got, err)
	}
	if _, err := workspace(p, true); err == nil {
		t.Fatal("strict workspace accepted bad paths")
	}
}
