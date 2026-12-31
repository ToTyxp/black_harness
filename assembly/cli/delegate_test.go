package cli

import (
	"errors"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type delegatePort struct {
	worktree.WorktreeOccPort
	open          worktree.OpenDelegationOptions
	action, value string
	confirm       worktree.StopConfirmCallable
	err           error
}

func (p *delegatePort) OpenDelegation(_ string, opts worktree.OpenDelegationOptions) (map[string]any, error) {
	p.action = "open"
	p.open = opts
	return map[string]any{"delegation_id": "d1", "state": "ACTIVE"}, p.err
}
func (p *delegatePort) ShrinkDelegation(_, _ string, allow []string) (map[string]any, error) {
	p.action, p.value = "shrink", allow[0]
	return map[string]any{"ok": true}, p.err
}
func (p *delegatePort) EscalateDelegation(_, _, reason string, stop worktree.StopConfirmCallable) (map[string]any, error) {
	p.action, p.value, p.confirm = "escalate", reason, stop
	return map[string]any{"ok": false}, p.err
}
func (p *delegatePort) AbortDelegation(_, _, reason string, stop worktree.StopConfirmCallable) (map[string]any, error) {
	p.action, p.value, p.confirm = "abort", reason, stop
	return map[string]any{"ok": true}, p.err
}
func (p *delegatePort) TakeoverDelegation(_, _, sha string) (map[string]any, error) {
	p.action, p.value = "takeover", sha
	return map[string]any{"ok": true}, p.err
}

func TestDelegateContract(t *testing.T) {
	var f struct {
		Cases []struct {
			Argv, Allow, Protect []string
			Action, Branch       string
			Receipt              map[string]any
		}
	}
	dispatchFixture(t, "clidelegate", &f)
	tc := f.Cases[0]
	a := dispatchArgs(t, tc.Argv)
	port := &delegatePort{}
	rt := dispatchRuntime(port)
	payload, code, err := HandleDelegate(rt, a)
	if err != nil || code != 0 || port.action != tc.Action || !reflect.DeepEqual(payload, tc.Receipt) {
		t.Fatal(payload, code, err)
	}
	p := port.open
	if !slices.Equal(p.Allow, tc.Allow) || !slices.Equal(p.Protect, tc.Protect) || p.Branch != tc.Branch || *p.MaxAttempts != vocab.IntegerOf(2) || *p.MaxParallel != vocab.IntegerOf(1) || *p.DeadlineTS != 2e9 {
		t.Fatal(p)
	}
	log := rt.Ledger.(*dispatchLedger)
	last := log.events[len(log.events)-1]
	if last.Action != "delegate_open" || *last.CorrelationID != "d1" || last.IsAnomaly {
		t.Fatal(last)
	}
	for _, tc := range []struct {
		action, want string
		code         int
	}{
		{"shrink", "src/**", 0}, {"escalate", "reason", 1}, {"takeover", "draft", 0}, {"abort", "reason", 0},
	} {
		a.Values["action"] = tc.action
		a.Values["reason"] = "reason"
		a.Values["draft_sha"] = "draft"
		port.confirm = nil
		_, code, err := HandleDelegate(rt, a)
		if err != nil || code != tc.code || port.action != tc.action || port.value != tc.want || (tc.action == "abort" || tc.action == "escalate") != (port.confirm != nil) {
			t.Fatal(tc, *port, code, err)
		}
	}
}

func TestDelegateRejections(t *testing.T) {
	port := &delegatePort{err: errors.New("store failed")}
	rt := dispatchRuntime(port)
	a := dispatchArgs(t, []string{"delegate", ".", "--action", "open", "--branch", "feat/example", "--goal", "goal", "--gate", "go test", "--allow", `["src"]`, "--deputy-id", "d"})
	guard := rt.Guard.(*dispatchGuard)
	guard.rejectPaths = true
	if _, _, err := HandleDelegate(rt, a); err == nil || port.action != "" {
		t.Fatal(err)
	}
	guard.rejectPaths, guard.rejectVerify = false, true
	if _, _, err := HandleDelegate(rt, a); err == nil || port.action != "" {
		t.Fatal(err)
	}
	guard.rejectVerify = false
	for _, field := range []string{"max_attempts", "max_parallel", "deadline_ts", "action"} {
		a.Values[field] = "invalid"
		if _, _, err := HandleDelegate(rt, a); err == nil || port.action != "" {
			t.Fatalf("%s reached port: %v", field, err)
		}
		a.Values[field] = nil
	}
	a.Values["action"] = "open"
	if _, _, err := HandleDelegate(rt, a); !errors.Is(err, port.err) || len(rt.Ledger.(*dispatchLedger).events) != 0 {
		t.Fatal(err)
	}
}
