package securityguard

import (
	"encoding/json"
	"os"
	"slices"
	"testing"
)

func TestGuardRootsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_roots.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Credentials, Sensitive, Readonly []string
			Role                             string `json:"scope_role"`
			Denial                           string `json:"slice_denial"`
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	f := fixture.Cases[0]
	if !slices.Equal(f.Credentials, CredentialRoots()) || !slices.Equal(f.Sensitive, CodexSensitivePaths()) || !slices.Equal(f.Readonly, WorkerReadonlyRoots()) {
		t.Fatalf("root policy differs from original %+v", f)
	}
	if scope := DefaultBranchWriteScope(); string(scope.Role) != f.Role || SliceWorktreeWriteDeny != f.Denial || len(scope.Protect)+len(scope.Allowed)+len(scope.Reserved) != 0 {
		t.Fatalf("wrong scope %+v", scope)
	}
}
