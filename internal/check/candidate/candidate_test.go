package candidate

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func newRepo(t *testing.T) repository {
	t.Helper()
	root := t.TempDir()
	r := repository{root, []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root,
		"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null",
		"GIT_AUTHOR_NAME=Tester", "GIT_AUTHOR_EMAIL=test@example.invalid",
		"GIT_COMMITTER_NAME=Tester", "GIT_COMMITTER_EMAIL=test@example.invalid",
	}}
	git(t, r, "init", "-q", "-b", "main")
	return r
}

func git(t *testing.T, r repository, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir, cmd.Env = r.root, r.env
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
	return strings.TrimSuffix(string(out), "\n")
}

func write(t *testing.T, dir, name, body string) {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
}

func read(t *testing.T, dir, name string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func requireError(t *testing.T, err error, message string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), message) {
		t.Fatalf("expected %q, got %v", message, err)
	}
}

func TestIndexAndCommit(t *testing.T) {
	r := newRepo(t)
	const name = "dir/a b\t\n.go"
	const body = "$Format:%H$\r\n\x00\xff\n"
	write(t, r.root, ".gitattributes", "dir/** export-ignore -text\n")
	write(t, r.root, name, body)
	git(t, r, "add", ".")
	git(t, r, "update-index", "--chmod=+x", "--", name)
	tree := git(t, r, "write-tree")
	index := read(t, r.root, ".git/index")
	write(t, r.root, name, "unstaged fix")
	write(t, r.root, "extra", "not staged")

	var path string
	check := func(dir, got, parent string) error {
		path = dir
		if got != tree || parent != "" || read(t, dir, name) != body {
			t.Fatalf("candidate mismatch %q, parent %q", got, parent)
		}
		info, err := os.Stat(filepath.Join(dir, name))
		if err != nil || info.Mode()&0100 == 0 {
			t.Fatalf("missing executable: %v, %v", info, err)
		}
		if _, err := os.Stat(filepath.Join(dir, "extra")); !os.IsNotExist(err) {
			t.Fatalf("unexpected working-tree file: %v", err)
		}
		return nil
	}
	if err := Check(r.root, r.env, "", check); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); path == "" || !os.IsNotExist(err) {
		t.Fatalf("temporary checkout not cleaned up: %q, %v", path, err)
	}
	if read(t, r.root, ".git/index") != index || read(t, r.root, name) != "unstaged fix" {
		t.Fatal("source index or working tree modified")
	}
	git(t, r, "commit", "-qm", "root")
	first := git(t, r, "rev-parse", "HEAD")
	git(t, r, "add", ".")
	git(t, r, "commit", "-qm", "second")
	if err := Check(r.root, r.env, first, check); err != nil {
		t.Fatal(err)
	}
	fail := errors.New("unit failed")
	err := Check(r.root, r.env, "HEAD", func(dir, tree, parent string) error {
		path = dir
		if parent != first || tree != git(t, r, "rev-parse", "HEAD^{tree}") || read(t, dir, name) != "unstaged fix" {
			t.Fatalf("bad second commit: %s %s", tree, parent)
		}
		return fail
	})
	if !errors.Is(err, fail) {
		t.Fatalf("lost visitor error: %v", err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("leaked failed checkout: %v", err)
	}
}

func TestAlternateIndex(t *testing.T) {
	r := newRepo(t)
	write(t, r.root, "file", "default index")
	git(t, r, "add", "file")
	override := r
	override.env = append(r.env, "GIT_INDEX_FILE=.git/alternate")
	write(t, r.root, "file", "alternate index")
	git(t, override, "add", "file")
	write(t, r.root, "file", "worktree")
	err := Check(r.root, override.env, "", func(dir, tree, parent string) error {
		if got := read(t, dir, "file"); got != "alternate index" {
			t.Fatalf("used %q", got)
		}
		return nil
	})
	if err != nil || git(t, r, "show", ":file") != "default index" {
		t.Fatalf("incorrect index handling: %v", err)
	}
}

func TestRejectChangedCandidate(t *testing.T) {
	r := newRepo(t)
	err := Check(r.root, r.env, "", func(dir, tree, parent string) error {
		if files, err := os.ReadDir(dir); err != nil || len(files) != 0 || tree == "" || parent != "" {
			t.Fatalf("initial tree %q %q: %v, %v", tree, parent, files, err)
		}
		write(t, r.root, "added", "new")
		git(t, r, "add", "added")
		return nil
	})
	requireError(t, err, "变化")

	for _, rev := range []string{"", "HEAD"} {
		err := Check(r.root, r.env, rev, func(dir, tree, parent string) error {
			git(t, r, "commit", "--allow-empty", "-qm", "same tree")
			return nil
		})
		requireError(t, err, "变化")
	}
	err = Check(r.root, r.env, "", func(dir, tree, parent string) error {
		write(t, r.root, ".git/index", "invalid index")
		return nil
	})
	requireError(t, err, "write-tree")
}

func TestRejectedInputs(t *testing.T) {
	r := newRepo(t)
	requireError(t, Check(t.TempDir(), r.env, "", nil), ".git")
	requireError(t, Check(r.root, r.env, "invalid", nil), "rev-parse")
	requireError(t, Check(r.root, append(r.env, "GIT_DIR=absent"), "", nil), "rev-parse")
	requireError(t, Check(r.root, append(r.env, "GIT_INDEX_FILE="+r.root), "", nil), r.root)
	_, err := r.committed("absent")
	requireError(t, err, "show")

	if err := os.Symlink("outside", filepath.Join(r.root, "link")); err != nil {
		t.Fatal(err)
	}
	git(t, r, "add", "link")
	requireError(t, Check(r.root, r.env, "", nil), "120000")
	git(t, r, "commit", "-qm", "symlink")
	git(t, r, "update-index", "--add", "--cacheinfo", "160000,"+git(t, r, "rev-parse", "HEAD")+",gitlink")
	requireError(t, Check(r.root, r.env, "", nil), "gitlink")
}

func TestExtractionErrors(t *testing.T) {
	r := newRepo(t)
	dir := t.TempDir()
	write(t, r.root, "file", "body")
	git(t, r, "add", "file")
	tree := git(t, r, "write-tree")
	record := "100644 blob " + git(t, r, "rev-parse", ":file") + "\t"
	requireError(t, r.extract("missing", dir), "ls-tree")
	requireError(t, r.extract(tree, dir), dir)
	for _, path := range []string{"../escape", "x/../other", ".Git/config"} {
		requireError(t, r.extractFile(record+path, dir), "非法")
	}
	requireError(t, r.extractFile("100644 blob missing\tfile", dir), "cat-file")
	write(t, dir, "same", "original")
	requireError(t, r.extractFile(record+"same/child", dir), "same")
	requireError(t, r.extractFile(record+"same", dir), "same")
	if read(t, dir, "same") != "original" {
		t.Fatal("overwrote existing file")
	}
}
