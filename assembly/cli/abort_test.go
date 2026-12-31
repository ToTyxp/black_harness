package cli

import (
	"errors"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

type abortPort struct {
	worktree.WorktreeOccPort
	got worktree.AbortLeaseOptions
	err error
}

func (p *abortPort) AbortLease(repo string, opts worktree.AbortLeaseOptions) (map[string]any, error) {
	p.got = opts
	return map[string]any{"ok": false, "state": "UNKNOWN", "lease_id": opts.LeaseID, "reason": "stop_unconfirmed"}, p.err
}

func TestAbortContract(t *testing.T) {
	var f struct {
		Cases []struct {
			Argv    []string
			Reason  string
			Receipt map[string]any
		}
	}
	dispatchFixture(t, "cliabort", &f)
	tc := f.Cases[0]
	args := dispatchArgs(t, tc.Argv)
	port := &abortPort{}
	rt := dispatchRuntime(port)
	payload, code, err := HandleAbort(rt, args)
	if err != nil || code != 1 || port.got.Reason != tc.Reason || port.got.ConfirmStopped == nil || !reflect.DeepEqual(payload, tc.Receipt) {
		t.Fatal(payload, code, err)
	}
	e := rt.Ledger.(*dispatchLedger).events[0]
	if !e.IsAnomaly || e.Action != "abort" || e.CorrelationID == nil || *e.CorrelationID != port.got.LeaseID {
		t.Fatal(e)
	}
	port.err = errors.New("store failed")
	if _, _, err := HandleAbort(rt, args); !errors.Is(err, port.err) {
		t.Fatal(err)
	}
	rt.Guard.(*dispatchGuard).rejectPaths = true
	if _, _, err := HandleAbort(rt, args); err == nil || errors.Is(err, port.err) {
		t.Fatal("missing host guard")
	}
	if len(rt.Ledger.(*dispatchLedger).events) != 1 {
		t.Fatal("emitted an extra completion event")
	}
}
