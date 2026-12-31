package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestGuardTraversalContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_traversal.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Raw                                                string
			Contained, Child, Protected, Slice, Store, Archive bool
		}
	}
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		if got, err := Contained(tc.Raw, "/r", false); err != nil || got != tc.Contained {
			t.Errorf("contained %q: %v %v", tc.Raw, got, err)
		}
		if got, err := StrictChild(tc.Raw, "/r"); err != nil || got != tc.Child {
			t.Errorf("child %q: %v %v", tc.Raw, got, err)
		}
		if got, err := TouchesProtectedGlobs(tc.Raw, "/r", []string{"protected/**"}); err != nil || got != tc.Protected {
			t.Errorf("protect %q: %v %v", tc.Raw, got, err)
		}
		if got, err := TouchesNamedSlice(tc.Raw); err != nil || got != tc.Slice {
			t.Errorf("slice %q: %v %v", tc.Raw, got, err)
		}
		if got, err := TouchesWorktreeRoot(tc.Raw); err != nil || got != tc.Store {
			t.Errorf("store %q: %v %v", tc.Raw, got, err)
		}
		if got, err := TouchesReviewArchive(tc.Raw); err != nil || got != tc.Archive {
			t.Errorf("archive %q: %v %v", tc.Raw, got, err)
		}
	}
}

func TestTraverseLinks(t *testing.T) {
	dir := t.TempDir()
	repo := filepath.Join(dir, "checkout")
	sub := filepath.Join(repo, "d", "target")
	if err := os.MkdirAll(sub, 0700); err != nil {
		t.Fatal(err)
	}
	t.Chdir(repo)
	for name, link := range map[string]string{
		"internal": "d/target", "absolute": sub, "pending": "missing", "external": dir,
		"back": "../checkout/d", "cycle": "cycle", "../alias": repo, "../outside": sub,
	} {
		if err := os.Symlink(link, name); err != nil {
			t.Fatal(err)
		}
	}
	for name, want := range map[string]bool{"internal/../f": true, "absolute": true, "pending": false, "external": false, "back": false, "../other": false, dir + "/alias/absolute": true} {
		if ok, err := Contained(name, repo, true); err != nil || ok != want {
			t.Errorf("write %q: %v %v", name, ok, err)
		}
	}
	if ok, err := Contained("pending", repo, false); err != nil || !ok {
		t.Fatal(ok, err)
	}
	if ok, err := StrictChild("pending", repo); err != nil || ok {
		t.Fatal(ok, err)
	}
	if _, err := pathVariants("pending", true); err == nil {
		t.Fatal("dangling write")
	}
	for name, pattern := range map[string]string{"internal/../f": "d/f", "../outside/new": "d/target/**"} {
		if yes, err := TouchesProtectedGlobs(name, repo, []string{pattern}); err != nil || !yes {
			t.Errorf("alias %s crossing %s: %v %v", name, pattern, yes, err)
		}
	}
	if _, err := TouchesProtectedGlobs("cycle", repo, nil); err == nil || err.Error() != "Symbolic link chain is cyclic or exceeds the hop limit." {
		t.Fatal(err)
	}
	if _, err := relativePaths("cycle", "/other-root"); err == nil {
		t.Fatal("outside alias loop")
	}
	if _, err := relativePaths("internal", "/other\x00"); err == nil {
		t.Fatal("NUL root")
	}
	var route traversal
	if _, _, err := route.follow("not-a-link", repo); err == nil {
		t.Fatal("missing link ignored")
	}
}
