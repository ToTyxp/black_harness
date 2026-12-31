package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
)

func TestGuardConfirmationContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_confirmation.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		Cases []struct {
			Request  guard.HostToolRequest
			Expected guard.GuardVerdict
		}
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range sample.Cases {
		name, args, err := mcp.NormalizeHostTool(tc.Request.ToolName, tc.Request.Args)
		if err != nil || name == "" {
			t.Fatal(name, err)
		}
		identity := Authenticate(tc.Request)
		if tc.Expected.Identity == nil || identity.Kind != tc.Expected.Identity.Kind {
			t.Fatal(identity, tc.Expected)
		}
		got := bbxRoleDenial(name, args, identity)
		if got == nil {
			got = bbxConfirmation(name, args, false)
		}
		if tc.Expected.Action == guard.VerdictAllow {
			if got != nil {
				t.Errorf("%s: unexpected restriction %+v", name, got)
			}
			continue
		}
		if got == nil || got.Action != tc.Expected.Action || got.Reason != tc.Expected.Reason || got.Rule != tc.Expected.Rule {
			t.Errorf("%s: got %+v want %+v", name, got, tc.Expected)
		}
	}
}

func TestGuardConfirmationHandoff(t *testing.T) {
	locked := guard.SessionIdentity{Kind: guard.AuthLocked, Lock: &guard.SubagentLock{Role: guard.RoleDeputy, Branch: "feat/job--dep-doc"}}
	for _, tc := range []struct {
		name   string
		args   map[string]any
		denied bool
	}{
		{"submit", nil, false},
		{"exec", nil, false},
		{"exec", map[string]any{"sandbox": "cow"}, true},
		{"delegate", map[string]any{"action": "shrink", "branch": locked.Lock.Branch}, false},
		{"delegate", map[string]any{"action": "escalate", "branch": "other"}, true},
		{"review", nil, true}, {"consult", nil, true}, {"merge-main", nil, true},
	} {
		got := bbxRoleDenial(tc.name, tc.args, locked)
		if (got != nil) != tc.denied || got != nil && (got.Action != guard.VerdictDeny || got.Rule != deputyRoleDenied) {
			t.Errorf("%s: %+v", tc.name, got)
		}
	}
	locked.Lock.Role = guard.RoleSquadLead
	if got := bbxRoleDenial("merge-main", nil, locked); got == nil || got.Rule != roleDenied {
		t.Fatal(got)
	}
	if got := bbxRoleDenial("review", nil, locked); got != nil {
		t.Fatal(got)
	}
	if got := bbxConfirmation("merge-main", nil, true); got != nil {
		t.Fatal("Codex must defer to OCC", got)
	}
	if got := bbxConfirmation("update-spec", nil, true); got == nil || got.Action != guard.VerdictAsk || got.Reason != "bbx update-spec" {
		t.Fatal(got)
	}
	if got := bbxConfirmation("gc", map[string]any{"apply": false}, true); got == nil || got.Action != guard.VerdictForceAsk || got.Reason != "bbx gc --apply" {
		t.Fatal(got)
	}
	if ForceAskFlag("gc", []string{"--other", "--apply=true"}) != "--apply" || ForceAskFlag("gc", []string{"--apply-now"}) != "" {
		t.Fatal("flag boundaries")
	}
}

func TestGuardConfirmationReasons(t *testing.T) {
	if confirmationMessage("confirm", nil) != "confirm." || confirmationMessage("confirm", []string{"a", "b"}) != "confirm (a, b)." {
		t.Fatal("confirmation message")
	}
	if hostDenial("blocked", "").Rule != protectedPath || hostDenial(SliceWorktreeWriteDeny, branchProtect).Rule != "guard:host.slice_write" {
		t.Fatal("wrong boundary")
	}
}
