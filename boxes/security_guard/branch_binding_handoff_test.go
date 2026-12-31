package securityguard

import (
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardBindingHandoff(t *testing.T) {
	lock := guard.SubagentLock{Role: guard.RoleSquadLead, Protect: []string{"Docs/**"}}
	input := guard.NewBranchWorktreeStatus("/child", true)
	input.Protect = []string{"docs/**", "keep"}
	input.ActiveDelegationScopes = [][]string{{"src/**"}}
	input.ActiveWorkerScopes = [][]string{{"check/**"}}
	status, err := branchStatus(fixtureBinding{status: &input}, "/repo", "feat/topic")
	if err != nil {
		t.Fatal(err)
	}
	input.Protect[1] = "changed"
	input.ActiveWorkerScopes[0][0] = "changed"
	scope, err := writeScope(lock, status)
	if err != nil || !slices.Equal(scope.Protect, []string{"docs/**", "keep"}) || len(scope.Reserved) != 2 {
		t.Fatal(scope, err)
	}
	for path, blocked := range map[string]bool{"keep": true, "docs/a": true, "check/a": true, "src/file": true, "ok": false} {
		if reason, err := scope.Denial("/child/"+path, "/child", false); err != nil || (reason != "") != blocked {
			t.Errorf("%q: %s, %v", path, reason, err)
		}
	}
}
