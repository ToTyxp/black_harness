package hooks

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type checkout struct {
	root, dir, binary string
	env               []string
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func rejects(t *testing.T, err error, detail string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), detail) {
		t.Fatalf("wanted error identifying %q, got %v", detail, err)
	}
}

func (c checkout) git(t *testing.T, args ...string) {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir, cmd.Env = c.root, c.env
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
}

func fixture(t *testing.T) checkout {
	t.Helper()
	root := t.TempDir()
	binary, err := os.Executable()
	must(t, err)
	c := checkout{
		root: root, dir: filepath.Join(root, ".git", "hooks"), binary: binary,
		env: []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root, "GIT_CONFIG_NOSYSTEM=1"},
	}
	c.git(t, "init", "--quiet", "--template=")
	return c
}

func assertAbsent(t *testing.T, path string) {
	t.Helper()
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Fatalf("unexpected residue at %s: %v", path, err)
	}
}

func assertBytes(t *testing.T, path string, want []byte) {
	t.Helper()
	got, err := os.ReadFile(path)
	must(t, err)
	if !bytes.Equal(want, got) {
		t.Fatalf("unexpected contents of %s", path)
	}
}

func TestInstallAndRefresh(t *testing.T) {
	c := fixture(t)
	want, err := os.ReadFile(c.binary)
	must(t, err)
	must(t, Install(c.root, c.env, c.binary))
	target := filepath.Join(c.dir, executable)
	first, err := os.Stat(target)
	must(t, err)
	for _, name := range []string{"pre-commit", "commit-msg", "post-commit"} {
		path := filepath.Join(c.dir, name)
		assertBytes(t, path, want)
		info, err := os.Stat(path)
		must(t, err)
		if info.Mode()&0100 == 0 || !os.SameFile(first, info) {
			t.Errorf("hook %s does not use the installed executable", name)
		}
	}
	must(t, Install(c.root, c.env, c.binary))
	second, err := os.Stat(target)
	must(t, err)
	if os.SameFile(first, second) {
		t.Fatal("refresh did not replace executable")
	}
	assertBytes(t, target, want)
	assertAbsent(t, target+".install")
}

func TestExternalLocation(t *testing.T) {
	c := fixture(t)
	outside := t.TempDir()
	rejects(t, Install(filepath.Join(outside, "missing"), c.env, c.binary), "git rev-parse")
	c.git(t, "config", "core.hooksPath", outside)
	rejects(t, Install(c.root, c.env, c.binary), "core.hooksPath")
	assertAbsent(t, c.dir)
	assertAbsent(t, filepath.Join(outside, executable))
	c.git(t, "config", "--unset", "core.hooksPath")
	must(t, os.Symlink(outside, c.dir))
	rejects(t, Install(c.root, c.env, c.binary), "hooks")
	assertAbsent(t, filepath.Join(outside, executable))
	must(t, os.Remove(c.dir))
	must(t, os.WriteFile(c.dir, nil, 0600))
	rejects(t, Install(c.root, c.env, c.binary), "expected local directory")
}

func TestExistingHookIsUntouched(t *testing.T) {
	c := fixture(t)
	must(t, os.Mkdir(c.dir, 0755))
	custom := filepath.Join(c.dir, "post-commit")
	want := []byte("user-owned")
	must(t, os.WriteFile(custom, want, 0755))
	rejects(t, Install(c.root, c.env, c.binary), "post-commit")
	assertBytes(t, custom, want)
	for _, name := range []string{"pre-commit", "commit-msg", executable, executable + ".install"} {
		assertAbsent(t, filepath.Join(c.dir, name))
	}
}

func TestRefreshRequiresOwnership(t *testing.T) {
	c := fixture(t)
	must(t, Install(c.root, c.env, c.binary))
	target := filepath.Join(c.dir, executable)
	custom := filepath.Join(c.dir, "pre-commit")
	must(t, os.Remove(custom))
	rejects(t, Install(c.root, c.env, c.binary), "unmanaged")
	assertAbsent(t, custom)
	must(t, os.Symlink(executable, custom))
	want := []byte("replaced binary")
	must(t, os.WriteFile(target, want, 0600))
	rejects(t, Install(c.root, c.env, c.binary), "unmanaged")
	assertBytes(t, target, want)
}

func TestStageErrors(t *testing.T) {
	c := fixture(t)
	target := filepath.Join(c.dir, executable)
	rejects(t, Install(c.root, c.env, filepath.Join(c.root, "absent")), "absent")
	rejects(t, Install(c.root, c.env, filepath.Join(c.root, ".git", "config")), "expected Go executable")
	rejects(t, publish(c.dir, c.dir, c.binary), c.dir)
	rejects(t, activate(c.dir, filepath.Join(c.dir, "absent"), "main"), "absent")
	must(t, os.Mkdir(target+".install", 0700))
	rejects(t, Install(c.root, c.env, c.binary), executable+".install")
	assertAbsent(t, target)
	assertAbsent(t, filepath.Join(c.dir, "pre-commit"))
}
