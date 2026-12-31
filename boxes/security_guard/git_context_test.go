package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestGitContextContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_gitcontext.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Command, Denied string }
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	p := ProtectedPaths{Home: "/home", Roots: map[string]struct{}{"/secret": {}}, ReadonlyRoots: map[string]struct{}{"/docs": {}}}
	for _, tc := range fixture.Cases {
		words, _ := VisibleExecution(SplitCommands(tc.Command, p.Home)[0])
		_, _, options := GitInvocation(words[1:])
		_, _, err := gitCWD(options, "/repo", p, "/repo", true, true)
		got := ""
		if err != nil {
			got = err.Error()
		}
		if got != tc.Denied {
			t.Fatalf("%s: %q, want %q", tc.Command, got, tc.Denied)
		}
	}
}

func TestGitDirectoryContext(t *testing.T) {
	root := t.TempDir()
	sub := filepath.Join(root, "sub")
	if err := os.Mkdir(sub, 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "loop")
	if err := os.Symlink("loop", link); err != nil {
		t.Fatal(err)
	}
	p := ProtectedPaths{Home: "/home"}
	if cwd, safe, err := gitCWD([]string{"-C", "", "-C", "sub", "--work-tree=here"}, root, p, root, false, false); err != nil || !safe || cwd != sub {
		t.Fatal(cwd, safe, err)
	}
	if _, safe, err := gitCWD([]string{"-c", "k=v"}, root, p, root, false, false); err != nil || safe {
		t.Fatal(safe, err)
	}
	for _, args := range [][]string{{"-C", "x\x00"}, {"-C", "loop"}, {"--config-env", "a=b"}} {
		if _, _, err := gitCWD(args, root, p, root, true, false); err == nil {
			t.Errorf("%q accepted", args)
		}
	}
	if cwd, err := branchGitCWD([]string{"-C", "", "-C", "sub"}, root, root, p); err != nil || cwd != sub {
		t.Fatal(cwd, err)
	}
	if err := os.WriteFile(filepath.Join(sub, ".git"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"-C", "x\x00"}, {"-C", "loop"}, {"-C", ".."}, {"-C", "sub"}, {"--namespace", "x"}} {
		if _, err := branchGitCWD(args, root, root, p); err == nil {
			t.Errorf("branch accepted %q", args)
		}
	}
}

func TestPathWithoutBoundary(t *testing.T) {
	p := ProtectedPaths{ReadonlyRoots: map[string]struct{}{"/docs": {}}}
	if reason, err := pathDenial("/public", p, "", true, false, false, false); err != nil || reason != "" {
		t.Fatal(reason, err)
	}
	if reason, err := pathDenial("/docs/x", p, "/repo", true, false, false, true); err != nil || reason != "Command path is outside the locked checkout." {
		t.Fatal(reason, err)
	}
}
