package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/pathrules"
)

func TestGuardPolicySandboxMatrix(t *testing.T) {
	data, err := os.ReadFile("../fixtures/guardpolicy.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Role, Sandbox, ID, Git, JJ string
			AllowGit, AllowJJ, Absent  bool
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("invalid guard policy fixture: %v", err)
	}
	p := guardpolicy.GetGuardPolicy()
	for _, tc := range fixture.Cases {
		got, present := p.RPCRoles[tc.Role][tc.Sandbox]
		if present == tc.Absent {
			t.Fatalf("%s/%s present=%v", tc.Role, tc.Sandbox, present)
		}
		if present && (got.PolicyID() != tc.ID || got.GitDirAccess != tc.Git || got.JJDirAccess != tc.JJ ||
			got.AllowGitWrite != tc.AllowGit || got.AllowJJ != tc.AllowJJ) {
			t.Errorf("policy %+v, expected %+v", got, tc)
		}
	}
	denied := p.Paths.NonCoordinatorDeniedSubpaths
	if len(denied) != 1 || len(denied[0]) != 2 || denied[0][0] != pathrules.Fold(".SYSTEM_GENERATED") || denied[0][1] != pathrules.Fold("Logs") {
		t.Fatalf("path rules mismatched: %v", denied)
	}
}
