package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"reflect"
	"slices"
	"testing"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type dispatchGuard struct {
	guard.SecurityGuardPort
	rejectPaths, rejectVerify bool
	paths                     []map[string]any
	commands                  []string
}

func (g *dispatchGuard) ValidateBBXPaths(_ string, values map[string]any, _ string, _ *string, _ bool) (*string, error) {
	g.paths = append(g.paths, values)
	if g.rejectPaths {
		reason := "deny path"
		return &reason, nil
	}
	return nil, nil
}
func (g *dispatchGuard) ValidateVerifyCommand(command, _ string) (*string, error) {
	g.commands = append(g.commands, command)
	if g.rejectVerify {
		reason := "deny command"
		return &reason, nil
	}
	return nil, nil
}

type dispatchLedger struct {
	ledger.FactLedgerPort
	events []ledger.FactEventInput
	err    error
}

func (l *dispatchLedger) AppendEvent(e ledger.FactEventInput) (vocab.EventID, error) {
	l.events = append(l.events, e)
	return "event", l.err
}

type waitPort struct {
	worktree.WorktreeOccPort
	got worktree.WaitAnyOptions
	err error
}

func (p *waitPort) WaitAny(repo string, opts worktree.WaitAnyOptions) (map[string]any, error) {
	p.got = opts
	return map[string]any{"timed_out": true, "pending": opts.LeaseIDs}, p.err
}

func dispatchRuntime(occ worktree.WorktreeOccPort) *container.RuntimeContainer {
	return &container.RuntimeContainer{Guard: &dispatchGuard{}, Ledger: &dispatchLedger{}, OCC: occ}
}

func dispatchArgs(t *testing.T, argv []string) grammar.Namespace {
	t.Helper()
	args, err := grammar.Parse(append([]string{"bbx"}, argv...))
	if err != nil {
		t.Fatal(err)
	}
	args, err = grammar.DecodeNamespace(args)
	if err != nil {
		t.Fatal(err)
	}
	return args
}

func dispatchFixture(t *testing.T, name string, target any) {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, target); err != nil {
		t.Fatal(err)
	}
}

func TestWaitContract(t *testing.T) {
	var f struct {
		Cases []struct {
			Argv, Leases []string
			Timeout      string
			Receipt      map[string]any
			Default      float64
			Limit        int
		}
	}
	dispatchFixture(t, "cliwait", &f)
	a := dispatchArgs(t, f.Cases[0].Argv)
	port := &waitPort{}
	rt := dispatchRuntime(port)
	payload, code, err := HandleWait(rt, a)
	want := f.Cases[0]
	if err != nil || code != 0 || a.Values["timeout_sec"] != want.Timeout || !slices.Equal(port.got.LeaseIDs, want.Leases) || *port.got.TimeoutSec != 0 {
		t.Fatal(payload, code, err)
	}
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal(data, &got); err != nil || !reflect.DeepEqual(got, want.Receipt) {
		t.Fatal(got, err)
	}
	event := rt.Ledger.(*dispatchLedger).events[0]
	if event.IsAnomaly || event.Action != "wait" || event.Component != "worktree_occ" {
		t.Fatal(event)
	}
	a.Values["timeout_sec"] = nil
	if _, _, err := HandleWait(rt, a); err != nil || *port.got.TimeoutSec != f.Cases[1].Default {
		t.Fatal(err)
	}
	port.err = errors.New("wait interrupted")
	if _, _, err := HandleWait(rt, a); !errors.Is(err, port.err) {
		t.Fatal(err)
	}
	rt.Guard.(*dispatchGuard).rejectPaths = true
	if _, _, err := HandleWait(rt, a); err == nil || errors.Is(err, port.err) {
		t.Fatal("missing host path check")
	}
	rt.Guard.(*dispatchGuard).rejectPaths = false
	for _, bad := range []string{"bad", "NaN", "-1", "Inf", "0x1p0", fmt.Sprint(f.Cases[1].Limit)} {
		a.Values["timeout_sec"] = bad
		var d *vocab.BbxError
		if _, _, err := HandleWait(rt, a); !errors.As(err, &d) || d.ExitCode != 2 || d.Code != "INVALID_ARGUMENTS" {
			t.Fatal(bad, err)
		}
	}
}

func TestLeaseDiagnosticPriority(t *testing.T) {
	rt := dispatchRuntime(&waitPort{})
	log := rt.Ledger.(*dispatchLedger)
	a := grammar.Namespace{Command: "submit", Values: map[string]any{"request_id": "req", "repo": "repo"}}
	for _, tc := range []struct {
		data          map[string]any
		code          int
		warning, kind string
	}{
		{map[string]any{"lease_index_warning": "index"}, 0, "index", "LEASE_INDEX_WARNING"},
		{map[string]any{"lease_index_warning": "index", "job_host_diag_warning": "diag"}, 0, "index diag", "TOOL_EXEC_ERROR"},
		{map[string]any{"ok": false}, 1, "", "TOOL_EXEC_ERROR"},
	} {
		p, code, err := leaseReceipt(rt, a, tc.data, time.Now())
		e := log.events[len(log.events)-1]
		if err != nil || code != tc.code || p["preflight_event_id"] != "event" || e.AnomalyType != tc.kind || !e.IsAnomaly || e.RawDiag != tc.warning || *e.CorrelationID != "req" || tc.data["preflight_event_id"] != nil {
			t.Fatal(p, e, err)
		}
	}
	log.err = errors.New("ledger unavailable")
	p, code, err := leaseReceipt(rt, a, map[string]any{"ok": false}, time.Now())
	if err != nil || code != 1 || p["preflight_event_id"] != nil {
		t.Fatalf("diagnostic failure masked verdict %v %d %v", p, code, err)
	}
}

// Captured from assembly.bbx_cli.main at 34b70c13 using a recording WaitAny.
// Neither accepted nor rejected cases start a real wait.
func TestWaitUnicodeDecimal(t *testing.T) {
	for _, tc := range []struct {
		raw     string
		seconds float64
	}{
		{"２", 2}, {" ٢.٥ ", 2.5}, {"१_०", 10}, {"𝟙.𝟚e+２", 120}, {"０", 0}, {"-０", math.Copysign(0, -1)},
	} {
		port := new(waitPort)
		args := dispatchArgs(t, []string{"wait", ".", "--branch=feat/test", "--timeout-sec=" + tc.raw})
		_, code, err := HandleWait(dispatchRuntime(port), args)
		got := port.got.TimeoutSec
		if err != nil || code != 0 || got == nil {
			t.Errorf("timeout %q failed before dispatch, exit %d, error %v", tc.raw, code, err)
			continue
		}
		if math.Float64bits(*got) != math.Float64bits(tc.seconds) {
			t.Errorf("timeout %q got %v, want %v", tc.raw, *got, tc.seconds)
		}
	}
	for _, raw := range []string{"０Ｘ１", "０x１p０", "1__０", "１２_", "１２．５", "²", "−１", "-１", "١e٩٩٩"} {
		port := new(waitPort)
		args := dispatchArgs(t, []string{"wait", ".", "--branch=feat/test", "--timeout-sec=" + raw})
		_, _, err := HandleWait(dispatchRuntime(port), args)
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.Code != "INVALID_ARGUMENTS" || failure.ExitCode != 2 || failure.Phase != "cli" || port.got.TimeoutSec != nil {
			t.Errorf("invalid timeout %q: err %v port %+v", raw, err, port.got)
		}
	}
}
