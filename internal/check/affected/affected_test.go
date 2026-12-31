package affected_test

import (
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/internal/check/affected"
	"bbx-go/internal/check/inventory"
)

func TestSelect(t *testing.T) {
	root := t.TempDir()
	env := []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root}
	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir, cmd.Env = root, env
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	write := func(name, text string) {
		t.Helper()
		path := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0644); err != nil {
			t.Fatal(err)
		}
	}
	git("init", "-q")
	write("a/a.go", "package a\n")
	write("a/old.go", "package a\nconst Old = 1\n")
	git("add", ".")
	git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
	parent := git("rev-parse", "HEAD")
	// Test imports may cause a cycle a -> b -> a. c depends transitively on a.
	packages := []inventory.Package{
		{Path: "bbx-go/c", Imports: []string{"bbx-go/b"}},
		{
			Path:         "bbx-go/a",
			Files:        []string{"bbx-go/a/a.go"},
			Declarations: []string{"bbx-go/a/old.go"},
			Tests:        []string{"bbx-go/a/a_test.go"},
			Imports:      []string{"bbx-go/b"},
		},
		{Path: "bbx-go/b", Declarations: []string{"bbx-go/b/b.go"}, Imports: []string{"bbx-go/a"}},
		{Path: "bbx-go/d"},
	}
	check := func(base, tree string, want ...string) {
		t.Helper()
		got, err := affected.Select(root, env, base, tree, packages)
		var names []string
		for _, pkg := range got {
			names = append(names, pkg.Path)
		}
		if err != nil || !slices.Equal(names, want) {
			t.Fatalf("Select(%s, %s) = %v, %v, want %v", base, tree, names, err, want)
		}
	}
	all := []string{"bbx-go/c", "bbx-go/a", "bbx-go/b", "bbx-go/d"}
	check("", git("write-tree"), all...)
	check(parent, git("write-tree"))
	write("docs/note with spaces.md", "changes\n")
	git("add", "docs")
	check(parent, git("write-tree"))
	write("a/a_test.go", "package a\n")
	git("add", "a/a_test.go")
	write("a/a.go", "package a\nfunc F() {}\n")
	check(parent, git("write-tree"), "bbx-go/a")
	git("add", "a/a.go")
	changedTree := git("write-tree")
	check(parent, changedTree, all[:3]...)
	// A local replacement must not hide the staged change or its importers.
	git("replace", changedTree, git("rev-parse", "HEAD^{tree}"))
	check(parent, changedTree, all[:3]...)
	git("replace", "-d", changedTree)
	git("restore", "--staged", "a/a.go")
	write("b/b.go", "package b\nconst B = 1\n")
	git("add", "b")
	check(parent, git("write-tree"), all[:3]...)
	git("restore", "--staged", "b")
	git("rm", "a/old.go")
	packages[1].Declarations = nil
	check(parent, git("write-tree"), all...)
	git("restore", "--staged", "--worktree", "a/old.go")
	// The destination alone is known, but the old file must force a full run.
	git("mv", "-f", "a/old.go", "b/b.go")
	check(parent, git("write-tree"), all...)
	git("restore", "--staged", ".")
	packages[1].Declarations = []string{"bbx-go/a/old.go"}
	write("go.mod", "module bbx-go\n")
	git("add", "go.mod")
	check(parent, git("write-tree"), all...)
	if _, err := affected.Select(root, env, parent, "missing-tree", packages); err == nil || !strings.Contains(err.Error(), "missing-tree") {
		t.Fatalf("expected missing tree diagnostic, got %v", err)
	}
}
