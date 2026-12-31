package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardBranchContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_branch.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		CWD   string
		Cases []struct {
			Command, Denied, Rule string
			Role                  guard.SubagentRole
			Protect               []string
			Frozen                bool
		}
	}
	if err = json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range sample.Cases {
		commands := SplitCommands(tc.Command, "/example/home")
		scope := BranchWriteScope{Role: tc.Role, Protect: tc.Protect}
		check := branchSequenceDenial(commands, scope)
		if check.Denied == "" {
			p := parseTurnSegment(t, tc.Command, sample.CWD)
			reason, delegate := branchProgramCheck(p, BranchCommand{Scope: scope, Mode: "child_wt", Writes: writesFiles(p)}, tc.Frozen)
			if delegate {
				t.Fatalf("unexpected dispatch %q", tc.Command)
			}
			if reason != "" {
				check = branchDenial(reason, scope)
			}
		}
		if check.Denied != tc.Denied || check.Rule != tc.Rule {
			t.Errorf("%q got %+v want %+v", tc.Command, check, tc)
		}
	}
}

func TestGuardBranchHandoff(t *testing.T) {
	for _, tc := range []struct {
		cmd, mode, want string
		delegate        bool
	}{
		{"git merge topic", "child_wt", deputyGitDeny, false},
		{"git status", "child_wt", "", true},
		{"touch file", "child_wt", "", true},
		{"echo x > out", "repo_readonly", "The repository is read-only for the branch lock.", false},
		{"cd src", "child_wt", "", false},
		{"cd src", "repo_readonly", branchProgramDeny, false},
		{"./cmd", "child_wt", uninspectableBranch, false},
		{"other", "child_wt", branchProgramDeny, false},
	} {
		p := parseTurnSegment(t, tc.cmd, "/example")
		reason, delegate := branchProgramCheck(p, BranchCommand{Scope: BranchWriteScope{Role: guard.RoleDeputy}, Mode: tc.mode, Writes: writesFiles(p)}, false)
		if reason != tc.want || delegate != tc.delegate {
			t.Errorf("%q got %q %v", tc.cmd, reason, delegate)
		}
	}
	for reason, rule := range map[string]string{outsideAllow: "guard:deputy.outside_allow", branchGlobDeny: "guard:deputy.protect", uninspectableBranch: branchProtect} {
		if result := branchDenial(reason, BranchWriteScope{Role: guard.RoleDeputy}); result.Rule != rule {
			t.Fatal(result)
		}
	}
}

func TestGuardReadonlyProgramChecks(t *testing.T) {
	for _, tc := range []struct {
		cmd              string
		writes, readonly bool
	}{
		{"git status", false, true}, {"git diff --output out", true, false},
		{"git clean -n", true, true}, {"git clean -ni", true, false}, {"git clean -f", true, false},
		{"sort --output=out", true, false}, {"sort input", false, false},
		{"sed -i text", true, false}, {"sed -n text", false, false},
		{"echo ok", false, true}, {"rg --pre helper", false, false},
	} {
		p := parseTurnSegment(t, tc.cmd, "/example")
		got := writesFiles(p)
		if got != tc.writes || sliceReadonly(p, got, true) != tc.readonly {
			t.Errorf("%q write=%v read=%v", tc.cmd, got, sliceReadonly(p, got, true))
		}
	}
}
