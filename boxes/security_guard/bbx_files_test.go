package securityguard

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/cli/mcp"
)

func TestGuardFilesContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_files.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		CWD   string
		Cases []struct {
			Cmd             string
			Args            map[string]any
			Expected, Child *string
			Archive         bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		got := ValidateBBXPaths(tc.Cmd, tc.Args, f.CWD, tc.Child, tc.Archive)
		if !reflect.DeepEqual(got, tc.Expected) {
			t.Errorf("%s %v: got %v, expected %v", tc.Cmd, tc.Args, got, tc.Expected)
		}
	}
}

func TestGuardFilesHandoff(t *testing.T) {
	p := ProtectedPaths{Home: "/home", Roots: flagSet("/blocked"), ReadonlyRoots: flagSet("/notes")}
	for _, tc := range []struct{ cmd, repo, expected string }{
		{"exec", "/notes", ""}, {"status", "/notes/child", ""}, {"review", "/notes", "BBX repository contains a protected path."},
		{"consult", "/blocked", "BBX repository contains a protected path."},
	} {
		args := map[string]any{"repo": tc.repo}
		if reason, err := bbxPathDenial(tc.cmd, args, "/repo", p, nil, false, false); err != nil || reason != tc.expected || args["repo"] != tc.repo {
			t.Fatal(tc, reason, err)
		}
	}
	if reason := ValidateBBXPaths("status", map[string]any{"repo": 1}, "/repo", nil, false); reason == nil || *reason != "BBX file operands cannot be verified." {
		t.Fatal(reason)
	}
	if reason, err := bbxFileDenial("exec", mcp.PathAccess{Path: "out", Write: true}, "/repo", p, nil, true, false); err != nil || reason != "" {
		t.Fatal(reason, err)
	}
}
