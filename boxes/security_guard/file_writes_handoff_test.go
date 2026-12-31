package securityguard

import (
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
	"testing"
)

func TestFileWritesHandoff(t *testing.T) {
	allowed, err := pathrules.CompileScope([]string{"src/**"}, true)
	if err != nil {
		t.Fatal(err)
	}
	ctx := BranchCommand{Boundary: "/repo", Mode: "child_wt", Paths: ProtectedPaths{Home: "/home"}, Scope: BranchWriteScope{Role: guard.RoleDeputy, Allowed: allowed}}
	for destination, want := range map[string]string{"src/new": "", "outside": outsideAllow} {
		parsed := ParsedSegment{CommandCWD: "/repo", Program: "mv", Args: []string{"src/a", destination}}
		if reason, err := BranchFileDenial(parsed, ctx); err != nil || reason != want {
			t.Fatal(reason, err)
		}
	}
}
