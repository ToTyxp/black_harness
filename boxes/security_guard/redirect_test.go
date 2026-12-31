package securityguard

import (
	"encoding/json"
	"os"
	"testing"
)

func TestGuardRedirectContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_redirect.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Command, Reason string }
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		segment := SplitCommands(tc.Command, "/home")[0]
		path := ProtectedPaths{Home: "/home", ProtectSliceWorktrees: true}
		reason, err := redirectDenial(segment, "/repo", path, "/repo", true, false, "child_wt", BranchWriteScope{Protect: []string{"keep/**"}})
		if err != nil || reason != tc.Reason {
			t.Errorf("%s: %s %v, want %s", tc.Command, reason, err, tc.Reason)
		}
	}
}
func TestRedirectErrors(t *testing.T) {
	segment := ShellCommand{Redirects: [][2]string{{">", "/bad\x00"}}}
	if _, err := redirectDenial(segment, "/repo", ProtectedPaths{}, "", false, false, "", BranchWriteScope{}); err == nil {
		t.Fatal("invalid path accepted")
	}
}
