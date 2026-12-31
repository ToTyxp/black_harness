package runtimeenv

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"os/user"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestPathSpellings(t *testing.T) {
	root := t.TempDir()
	t.Chdir(root)
	must(t, os.MkdirAll("Real/home", 0700))
	must(t, os.Symlink("Real/home", "alias"))
	must(t, os.Symlink("absent", "dangling"))
	must(t, os.Symlink("loop", "loop"))
	env := map[string]string{"HOME": "alias"}
	t.Setenv("HOME", root+"/alias")
	if ResolveHostHome(env) != root+"/alias" || ExpandHostPath("~/plan", env, "") != root+"/alias/plan" {
		t.Fatal("home alias canonicalized prematurely")
	}
	if ResolveConfigDir(env) != root+"/Real/home/.config/bbx-runtime" {
		t.Fatal("managed home unresolved")
	}
	if got := ResolveCanonicalPath("~/New/File"); got != root+"/Real/home/New/File" {
		t.Fatal(got)
	}
	if name := ResolveCanonicalPath("alias/../home/../new"); name != root+"/Real/new" {
		t.Fatal(name)
	}
	if name := ResolveCanonicalPath("dangling/new"); name != root+"/absent/new" {
		t.Fatal(name)
	}
	if name := ResolvePath("loop"); name != root+"/loop" {
		t.Fatal(name)
	}
	if name := canonicalDirectory(^uintptr(0), root, root+"/new"); name != root+"/new" {
		t.Fatal(name)
	}
	if name := recoverSpelling(root+"/absent", root+"/absent/new"); name != root+"/absent/new" {
		t.Fatal(name)
	}
	if _, err := os.Stat("Real/home/New"); !os.IsNotExist(err) {
		t.Fatal("created missing path")
	}
	if _, err := os.Stat("real"); err == nil && ResolveCanonicalPath("real/New") != root+"/Real/New" {
		t.Fatal("directory case not recovered")
	}
	if ExpandHostPath("", env, "") != "." || ExpandHostUser("", root) != "" || ExpandHostUser("~//", root) != root+"//" {
		t.Fatal("path and raw operand confused")
	}
}

func TestNamedHome(t *testing.T) {
	lookup := func(name string) (*user.User, error) {
		if name == "unknown" {
			return nil, errors.New("not found")
		}
		return &user.User{HomeDir: "/"}, nil
	}
	for raw, want := range map[string]string{"~unknown/keep": "~unknown/keep", "~account": "/", "~account/a": "/a"} {
		if got := expandUser(raw, "", lookup); got != want {
			t.Errorf("%q => %q", raw, got)
		}
	}
}

func TestIdentity(t *testing.T) {
	root := t.TempDir()
	alias := root + "/alias"
	must(t, os.Symlink(root, alias))
	if SandboxPrefix("turn", alias) != SandboxPrefix("turn", root) || SandboxPrefix("turn", root) == SandboxPrefix("turn", root+"/other") {
		t.Fatal("sandbox identity")
	}
	exact := strings.Repeat("a", 90)
	if got := ResolvePoolSocketPath(exact, ""); got != exact+"/pool.sock" {
		t.Fatal(got)
	}
	config := root + "/" + exact
	sum := sha256.Sum256([]byte(fmt.Sprint(os.Getuid()) + config))
	suffix := fmt.Sprintf("/bbx-runner-%x/pool.sock", sum[:8])
	if got := ResolvePoolSocketPath(config, ""); got != "/tmp"+suffix {
		t.Fatal(got)
	}
	if got := ResolvePoolSocketPath(alias+"/"+exact, root); got != root+suffix {
		t.Fatal(got)
	}
}

func TestSnapshot(t *testing.T) {
	root := t.TempDir()
	old := root + "/old/bbx-runtime"
	current := root + "/current"
	must(t, os.MkdirAll(old, 0700))
	must(t, os.Mkdir(root+"/new", 0700))
	must(t, VerifyCurrentSnapshot(root))
	for _, target := range []string{"", "missing", "current", "new", "old"} {
		if target != "" {
			must(t, os.Symlink(target, current))
		}
		err := VerifyCurrentSnapshot(old)
		if target == "old" {
			must(t, err)
			must(t, VerifyCurrentSnapshot(current+"/bbx-runtime"))
		} else if e, ok := err.(*vocab.BbxError); !ok || e.Code != "STALE_SNAPSHOT" || e.Phase != "release" || e.Message != "Retry through releases/current" {
			t.Errorf("target %q: %v", target, err)
		}
		if target != "" {
			must(t, os.Remove(current))
		}
	}
}

func TestGitPointers(t *testing.T) {
	root := t.TempDir()
	primary := root + "/main repo"
	linked := root + "/linked"
	gitdir := primary + "/.git/worktrees/linked"
	must(t, os.MkdirAll(gitdir, 0700))
	must(t, os.MkdirAll(linked+"/src", 0700))
	marker := linked + "/.git"
	common := gitdir + "/commondir"
	check := func(repo, want string) {
		t.Helper()
		if got, err := ResolvePrimaryWorktree(repo); err != nil || got != want {
			t.Errorf("%s => %s, %v", repo, got, err)
		}
	}
	reject := func() {
		t.Helper()
		if got, err := ResolvePrimaryWorktree(linked); err == nil || got != "" {
			t.Errorf("bad pointer accepted %q", got)
		}
	}
	check(primary, primary)
	if root := currentWorktree("/"); root != "/" {
		t.Errorf("root %q", root)
	}
	must(t, os.WriteFile(marker, []byte("gitdir: \n"), 0600))
	reject()
	must(t, os.WriteFile(marker, []byte("gitdir: ../main repo/.git/worktrees/linked\r\n"), 0600))
	check(linked, linked)
	must(t, os.WriteFile(common, []byte("\n"), 0600))
	reject()
	must(t, os.WriteFile(common, []byte("../..\n"), 0600))
	check(linked+"/src", primary)
	must(t, os.WriteFile(marker, []byte("gitdir: "+gitdir), 0600))
	must(t, os.WriteFile(common, []byte(filepath.Join(primary, ".git")), 0600))
	check(linked, primary)
	for _, path := range []string{marker, common} {
		must(t, os.Chmod(path, 0))
		reject()
		must(t, os.Chmod(path, 0600))
	}
}
