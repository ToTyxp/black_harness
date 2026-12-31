package securityguard_test

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"

	security "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
)

type relayLookup struct {
	guard.BranchBindingLookup
	status *guard.BranchWorktreeStatus
	err    error
}

func (r relayLookup) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	if repo != "/project" || branch != "feat/a" {
		return nil, errors.New("unexpected lookup")
	}
	return r.status, r.err
}
func relayBranch() relayLookup {
	status := guard.NewBranchWorktreeStatus("/child", true)
	status.Protect = []string{"Docs/**"}
	return relayLookup{status: &status}
}

func TestGuardRelayContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_relay.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Request guard.HostToolRequest
			Verdict guard.GuardVerdict
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for i, c := range f.Cases {
		got := security.RelayDecision(c.Request, security.Authenticate(c.Request), relayBranch())
		if !reflect.DeepEqual(got, &c.Verdict) {
			t.Fatalf("%d: got %+v want %+v", i, got, c.Verdict)
		}
	}
}

func TestGuardRelayHandoff(t *testing.T) {
	req := guard.NewHostToolRequest("invoke_subagent")
	req.Workspace = "/project"
	const lock = "[SUBAGENT_LOCK role=squad_lead branch=feat/a repo=/project protect=docs/**]"
	req.LastUserInput = `{"bbx_relay":"start","tier":"inherit","lock":"` + lock + `"}`
	squad := map[string]any{"TypeName": lead.SquadAgent, "Prompt": lock}
	check := func(binding guard.BranchBindingLookup, action guard.VerdictAction) {
		t.Helper()
		got := security.RelayDecision(req, security.Authenticate(req), binding)
		if got == nil || got.Action != action {
			t.Fatalf("got %+v, want %s", got, action)
		}
	}
	req.Args["Subagents"] = []any{squad}
	check(relayBranch(), guard.VerdictAbstain)
	check(nil, guard.VerdictDeny)
	check(relayLookup{}, guard.VerdictDeny)
	check(relayLookup{err: errors.New("unavailable")}, guard.VerdictDeny)
	req.Subagent = true
	check(relayBranch(), guard.VerdictDeny)
	req.Subagent = false
	wrong := relayBranch()
	wrong.status.Protect = []string{"other/**"}
	check(wrong, guard.VerdictDeny)
	wrong.status = relayBranch().status
	wrong.status.DelegationID = "other"
	check(wrong, guard.VerdictDeny)
	for _, group := range []any{1, []any{"text"}, []any{}, []any{squad, squad}} {
		req.Args["Subagents"] = group
		check(relayBranch(), guard.VerdictDeny)
	}
	req.Workspace = "/other"
	check(relayBranch(), guard.VerdictDeny)
	req.LastUserInput = `{"bbx_relay":"start"}`
	check(relayBranch(), guard.VerdictDeny)
	req.LastUserInput = `{"bbx_relay":`
	got := security.RelayDecision(req, security.Authenticate(req), relayBranch())
	if got == nil || got.Action != guard.VerdictDeny || got.Reason != "Invalid relay JSON." {
		t.Fatalf("bad envelope: %+v", got)
	}
	for _, plain := range []string{"hello", "{", `{"task":"other"}`} {
		req.LastUserInput = plain
		if got := security.RelayDecision(req, security.Authenticate(req), relayBranch()); got != nil {
			t.Fatalf("nonrelay intercepted: %+v", got)
		}
	}
}
