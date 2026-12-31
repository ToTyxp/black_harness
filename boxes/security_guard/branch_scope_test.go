package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
)

func TestGuardScopeContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_scope.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Raw, Denial     string
			Deputy, Subtree bool
		}
	}
	if err = json.Unmarshal(b, &f); err != nil {
		t.Fatal(err)
	}
	allowed, err := pathrules.CompileScope([]string{"src/**"}, true)
	if err != nil {
		t.Fatal(err)
	}
	reserved, err := pathrules.CompileScope([]string{"src/held/**"}, true)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		scope := DefaultBranchWriteScope()
		scope.Allowed = allowed
		scope.Reserved = []pathrules.Scope{reserved}
		scope.Protect = []string{"src/key", "src/keep/config", "src/**/secret"}
		if tc.Deputy {
			scope.Role = guard.RoleDeputy
		}
		if got, err := scope.Denial(tc.Raw, "/repo", tc.Subtree); err != nil || got != tc.Denial {
			t.Errorf("%+v: %q %v", tc, got, err)
		}
	}
}
func TestGuardScopeErrors(t *testing.T) {
	base := t.TempDir()
	loop := filepath.Join(base, "loop")
	if err := os.Symlink(loop, loop); err != nil {
		t.Fatal(err)
	}
	s := DefaultBranchWriteScope()
	if _, err := s.Denial(loop, base, true); err == nil {
		t.Fatal("cycle")
	}
	s.Protect = []string{"../escape"}
	if _, err := s.Denial(base+"/file", base, false); err == nil {
		t.Fatal("bad protection")
	}
	s.Protect = []string{"other"}
	if got, err := s.Denial(base, base, false); err != nil || got != "" {
		t.Fatal(got, err)
	}
	if got, err := s.Denial(base+"/file", base, true); err != nil || got != "" {
		t.Fatal(got, err)
	}
	bad := base + "/x\x00"
	s.Role = guard.RoleDeputy
	if _, err := s.Denial(bad, base, true); err == nil {
		t.Fatal("bad delegated path")
	}
	s.Role = guard.RoleSquadLead
	s.Reserved = []pathrules.Scope{nil}
	if _, err := s.Denial(bad, base, false); err == nil {
		t.Fatal("bad reserved path")
	}
}
