package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestGuardLeaseContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_lease.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Lock, Child string
		Cases       []struct {
			Tool, Action, Reason, Rule string
			Args                       map[string]any
		}
	}
	if err = json.Unmarshal(b, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	lock := Authenticate(guard.HostToolRequest{LastUserInput: f.Lock}).Lock
	for i, tc := range f.Cases {
		cmd, ok := mcp.Subcommand(tc.Tool)
		if !ok {
			t.Fatal(tc.Tool)
		}
		why := "Reserved delegation branch."
		if !reservedBranch(cmd, tc.Args, false) {
			why, err = checkBranchBBX(cmd, tc.Args, "/example", ProtectedPaths{Home: "/home"}, *lock, nil, guard.HostToolRequest{}, guard.NewBranchWorktreeStatus(f.Child, true))
		}
		if err != nil || why != tc.Reason || (why == "") != (tc.Action == "allow") || why != "" && tc.Rule != branchProtect {
			t.Errorf("%d %q %v, want %+v", i, why, err, tc)
		}
	}
}

type delegationLookup struct {
	guard.BranchBindingLookup
	current snapshot.BranchInstanceSnapshot
	child   guard.BranchWorktreeStatus
}

func (l delegationLookup) ActiveBranch(repo, branch string) (snapshot.BranchInstanceSnapshot, error) {
	return l.current, nil
}
func (l delegationLookup) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	return &l.child, nil
}

func TestGuardLeaseHandoff(t *testing.T) {
	lock := guard.SubagentLock{Repo: "/project", Branch: "feat/job", Role: guard.RoleSquadLead}
	status := guard.NewBranchWorktreeStatus("/child", true)
	binding := delegationLookup{current: snapshot.NewBranchInstanceSnapshot("refs/heads/feat/job", "instance"), child: guard.NewBranchWorktreeStatus("/deputy", true)}
	binding.child.DelegationID = "doc"
	binding.child.DelegationParentRef = "refs/heads/feat/job"
	binding.child.DelegationState = "ACTIVE"
	for _, tc := range []struct {
		command, action, branch string
		ok                      bool
	}{
		{"delegate", "open", "feat/job", true},
		{"delegate", "open", "feat/other", false},
		{"delegate", "abort", "feat/job--dep-doc", true},
		{"delegate", "takeover", "feat/job--dep-doc", false},
		{"delegate", "shrink", "feat/job--dep-doc", false},
		{"merge-branch", "", "job--dep-doc", true},
		{"merge-branch", "", "other--dep-doc", false},
	} {
		args := map[string]any{"action": tc.action, "branch": tc.branch}
		if got := leadDelegationAllowed(tc.command, args, lock, status, binding); got != tc.ok {
			t.Fatal(tc)
		}
	}
	args := map[string]any{"branch": "feat/job--dep-doc", "action": "takeover"}
	binding.child.DelegationState = "ESCALATED"
	if !leadDelegationAllowed("delegate", args, lock, status, binding) || leadDelegationAllowed("delegate", args, lock, status, nil) {
		t.Fatal("takeover binding")
	}
	lock.Branch = "main"
	if leadDelegationAllowed("delegate", args, lock, status, binding) {
		t.Fatal("invalid parent")
	}
	if !reservedBranch("branch", map[string]any{"base": "feat/p--dep-a"}, false) || !reservedBranch("delegate", map[string]any{"action": "open", "branch": "feat/p", "deputy_id": "p--dep-a"}, false) {
		t.Fatal("reserved branch accepted")
	}
	for branch, blocked := range map[string]bool{"feat/p--dep-a": false, "feat/p--dep-a--dep-b": true, "feat/p--DEP-a": true} {
		if reservedBranch("submit", map[string]any{"branch": branch}, true) != blocked {
			t.Fatal(branch)
		}
	}
}

func TestGuardLeaseRejectedPayloads(t *testing.T) {
	lock := guard.SubagentLock{Repo: "/project", Branch: "feat/topic--dep-doc", Role: guard.RoleDeputy}
	status := guard.NewBranchWorktreeStatus("/child", true)
	status.AllowedScope = []string{"src/**"}
	check := func(name string, args map[string]any, deny bool) {
		t.Helper()
		reason, err := checkBranchBBX(name, args, "/example", ProtectedPaths{}, lock, nil, guard.HostToolRequest{}, status)
		if (reason != "" || err != nil) != deny {
			t.Errorf("%s %v: %s %v", name, args, reason, err)
		}
	}
	check("submit", map[string]any{"slices": "-"}, true)
	check("status", map[string]any{"repo": false}, true)
	check("wait", nil, true)
	check("wait", map[string]any{"branch": "main"}, true)
	check("run", map[string]any{"run_id": "run"}, true)
	for _, allow := range []any{false, []string{"../invalid"}, status.AllowedScope} {
		check("delegate", map[string]any{"action": "shrink", "allow": allow}, true)
	}
	args := map[string]any{"action": "shrink", "allow": []string{"src/readme"}}
	check("delegate", args, false)
	status.AllowedScope = []string{"../invalid"}
	check("delegate", args, true)
}
