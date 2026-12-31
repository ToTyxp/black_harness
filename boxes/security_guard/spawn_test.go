package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
)

func spawnBinding() delegationLookup {
	b := delegationLookup{child: guard.NewBranchWorktreeStatus("/child", true)}
	b.child.DelegationID = "d"
	b.child.DelegationParentRef = "refs/heads/feat/topic"
	b.child.DelegationState = "ACTIVE"
	b.child.DelegationGeneration = 1
	return b
}

func TestGuardSpawnContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_spawn.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Lock, Deputy string
		Cases        []struct {
			Tool, Reason, Rule string
			Args               map[string]any
			Action             guard.VerdictAction
			Deputy             bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for i, tc := range f.Cases {
		req := guard.HostToolRequest{ToolName: tc.Tool, Args: tc.Args, LastUserInput: f.Lock}
		if tc.Deputy {
			req.LastUserInput = f.Deputy
		}
		id := Authenticate(req)
		tool, deny, err := routeHostTool(req, id)
		if err != nil || deny != nil || !tool.lockedSpawn || id.Lock == nil {
			t.Fatal(i, tool, deny, err)
		}
		got := lockedSpawn(req, *id.Lock, spawnBinding())
		if got.Action != tc.Action || got.Reason != tc.Reason || got.Rule != tc.Rule {
			t.Errorf("%d %+v, want %+v", i, got, tc)
		}
	}
}

func TestGuardSpawnHandoff(t *testing.T) {
	lock := guard.SubagentLock{Role: guard.RoleSquadLead, Repo: "/project", Branch: "feat/topic", Protect: []string{"docs/**"}}
	b := spawnBinding()
	b.child.Protect = []string{"Docs/**"}
	spec := map[string]any{"TypeName": lead.DeputyAgent, "Prompt": "[SUBAGENT_LOCK role=deputy branch=feat/topic--dep-doc parent=feat/topic delegation=d gen=1 repo=/project]\nRead"}
	args := map[string]any{"Subagents": []any{spec}}
	if !validDeputyLaunch(args, lock, b) {
		t.Fatal("snapshot protection was not inherited")
	}
	args["Subagents"] = []any{spec, map[string]any{"TypeName": "other"}}
	if validDeputyLaunch(args, lock, b) {
		t.Fatal("mixed dispatch accepted")
	}
	b.child.Protect = []string{"../invalid"}
	if validDeputyLaunch(spec, lock, b) {
		t.Fatal("invalid snapshot accepted")
	}
}
