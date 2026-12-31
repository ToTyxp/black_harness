package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestProtectedPathsContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_touches.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Raw                          string
			Read, Write, Slice, Readonly bool
		}
	}
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	p := ProtectedPaths{Home: "/home", Roots: map[string]struct{}{"/private/data": {}}, Checkout: "/repo", ReadonlyRoots: map[string]struct{}{"/ro": {}}, ProtectSliceWorktrees: true, Host: true, Scratch: []string{"/ro/scratch"}, DeniedSubpaths: [][]string{{".system_generated", "logs"}}}
	for _, tc := range fixture.Cases {
		if got, err := p.Touches(tc.Raw, TouchOptions{}); got != tc.Read || err != nil {
			t.Errorf("read %s, %v, %v", tc.Raw, got, err)
		}
		if got, err := p.Touches(tc.Raw, TouchOptions{IncludeAncestors: true}); got != tc.Write || err != nil {
			t.Errorf("write %s, %v, %v", tc.Raw, got, err)
		}
		if got, err := p.TouchesSliceWorktree(tc.Raw, false); got != tc.Slice || err != nil {
			t.Errorf("slice %s, %v, %v", tc.Raw, got, err)
		}
		if got, err := p.IsReadonlyAllowed(tc.Raw); got != tc.Readonly || err != nil {
			t.Errorf("readonly %s, %v, %v", tc.Raw, got, err)
		}
	}
}

func TestProtectedGlobs(t *testing.T) {
	root := t.TempDir()
	private := filepath.Join(root, "secret")
	work := filepath.Join(root, ".bbx-worktrees-t")
	child := filepath.Join(work, "children", "one")
	for _, name := range []string{private, child} {
		if err := os.MkdirAll(name, 0700); err != nil {
			t.Fatal(err)
		}
	}
	for alias, target := range map[string]string{
		"visible": private, ".invisible": private, "sibling": work, "dir": filepath.Dir(child), "loop": "loop", "broken": "missing", "sibling-active": work + "/wt-active",
	} {
		if err := os.Symlink(target, filepath.Join(root, alias)); err != nil {
			t.Fatal(err)
		}
	}
	p := ProtectedPaths{Host: true, Roots: map[string]struct{}{private: {}}, ProtectSliceWorktrees: true, DeniedSubpaths: [][]string{{".internal", "denied"}}}
	opts := TouchOptions{IncludeAncestors: true, Patterns: true}
	if got, err := p.Touches(root+"/vis*/future", opts); err != nil || !got {
		t.Fatal(got, err)
	}
	if _, err := p.Touches(root+"/brok*/future", opts); err == nil {
		t.Fatal("globbed dangling link was ignored")
	}
	if got := globTargets(root + "/*"); slices.Contains(got, root+"/.invisible") || !slices.Contains(got, root+"/visible") {
		t.Fatalf("leading dot expansion %v", got)
	}
	for name, want := range map[string]bool{"sibl?ng/future": true, "sibling-active/../children/one": true, "dir/one": false, ".bbx-*/children/*": true, ".bbx-worktrees-t/children/delegations/*": true, "other*": false} {
		if got, err := p.TouchesSliceWorktree(root+"/"+name, true); err != nil || got != want {
			t.Errorf("slice %q: %v %v", name, got, err)
		}
	}
	if yes, err := (ProtectedPaths{}).TouchesSliceWorktree(work, false); yes || err != nil {
		t.Fatal(yes, err)
	}
	if _, err := p.TouchesSliceWorktree(root+"/loop", false); err == nil {
		t.Fatal("cycle accepted")
	}
	if _, err := p.Touches(root+"/broken", opts); err == nil {
		t.Fatal("dangling write")
	}
	if _, err := p.Touches("a\x00b", opts); err == nil {
		t.Fatal("NUL accepted")
	}
	p.Scratch = []string{root}
	if _, err := p.Touches(root+"/loop", opts); err == nil {
		t.Fatal("scratch cycle accepted")
	}
}

func TestProtectedPatternAndTurn(t *testing.T) {
	p := ProtectedPaths{Host: true, Roots: map[string]struct{}{"/test/secret": {}}, DeniedSubpaths: [][]string{{".internal", "denied"}}}
	for name, want := range map[string]bool{"sec*/new": true, ".internal/den*/new": true, "public*/future": false} {
		if got, err := p.Touches("/test/"+name, TouchOptions{Patterns: true, IncludeAncestors: true}); err != nil || got != want {
			t.Errorf("protected glob %q %v %v", name, got, err)
		}
	}
	read := false
	policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{Role: "exec", Sandbox: "readonly", CWD: "/test"})
	if err != nil {
		t.Fatal(err)
	}
	p = ProtectedPaths{Turn: &policy}
	for raw, want := range map[string]bool{"/test/a": false, "/else": true, "/test/.git/config": true} {
		if got, err := p.Touches(raw, TouchOptions{Write: &read}); err != nil || got != want {
			t.Errorf("turn grant %q %v %v", raw, got, err)
		}
	}
}
