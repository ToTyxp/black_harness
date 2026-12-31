package securityguard_test

import (
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestProtectedProfilesHandoff(t *testing.T) {
	writable := []string{"/checkout"}
	policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{Role: "review", Sandbox: "cow", CWD: "/checkout", WritableRoots: writable, Filesystem: map[string]string{"/checkout/private": "none", "/checkout/ro": "read"}})
	if err != nil {
		t.Fatal(err)
	}
	paths, err := securityguard.ProtectedPathsForTurn("/home", policy)
	if err != nil {
		t.Fatal(err)
	}
	for path, want := range map[string]bool{"/checkout/ro/file": true, "/checkout/public": false, "/checkout/private/data": true, "/sibling": true} {
		blocked, err := paths.Touches(path, securityguard.TouchOptions{IncludeAncestors: true})
		if err != nil || blocked != want {
			t.Errorf("%s denied %v, want %v, err %v", path, blocked, want, err)
		}
	}
}
