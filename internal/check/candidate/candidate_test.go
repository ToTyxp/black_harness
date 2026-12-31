package candidate

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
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
		_, err := parseBlob(record + path)
		requireError(t, err, "非法")
	}
	write(t, dir, "same", "original")
	for _, path := range []string{"same/child", "same"} {
		b, err := parseBlob(record + path)
		if err != nil {
			t.Fatal(err)
		}
		cmd := r.command("cat-file", "--batch")
		cmd.Stdin = strings.NewReader(b.oid + "\n")
		requireError(t, extractBatch(cmd, []blob{b}, dir), "same")
	}
	if read(t, dir, "same") != "original" {
		t.Fatal("overwrote existing file")
	}
}

func TestBatchBoundariesAndProcessCount(t *testing.T) {
	r := newRepo(t)
	body := strings.Repeat("\x00\xff\n123 blob 4\nx", 8000)
	files := map[string]string{"a": "", "b": body, "c\n\tz": body, "sub/program": "tail without newline", "z": "\n"}
	for name, value := range files {
		write(t, r.root, name, value)
	}
	git(t, r, "add", ".")
	git(t, r, "update-index", "--chmod=+x", "--", "sub/program")
	tree := git(t, r, "write-tree")
	index := read(t, r.root, ".git/index")
	write(t, r.root, "b", "worktree edit")
	trace := filepath.Join(r.root, ".git", "events.jsonl")
	env := append(r.env, "GIT_TRACE2_EVENT="+trace)
	err := Check(r.root, env, "", func(dir, got, parent string) error {
		if got != tree || parent != "" {
			t.Fatalf("wrong snapshot %s %s", got, parent)
		}
		for name, value := range files {
			if read(t, dir, name) != value {
				t.Errorf("wrong bytes: %q", name)
			}
			info, err := os.Stat(filepath.Join(dir, name))
			if err != nil || !info.Mode().IsRegular() || (info.Mode()&0100 != 0) != (name == "sub/program") {
				t.Errorf("wrong mode: %q %v %v", name, info, err)
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if read(t, r.root, ".git/index") != index || read(t, r.root, "b") != "worktree edit" {
		t.Fatal("index or worktree modified")
	}
	processes := 0
	for line := range strings.Lines(read(t, r.root, ".git/events.jsonl")) {
		var event struct {
			Event string
			Argv  []string
		}
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			t.Fatal(err)
		}
		if event.Event == "start" && slices.Contains(event.Argv, "cat-file") {
			if !slices.Contains(event.Argv, "--batch") {
				t.Fatalf("not a batch: %q", event.Argv)
			}
			processes++
		}
	}
	if processes != 1 {
		t.Fatalf("expected one cat-file process for %d files, got %d", len(files), processes)
	}
}

func TestMissingObjectStopsVisit(t *testing.T) {
	r := newRepo(t)
	write(t, r.root, "valid", strings.Repeat("data\n", 50000))
	git(t, r, "add", "valid")
	valid := git(t, r, "rev-parse", ":valid")
	missing := strings.Repeat("f", len(valid))
	cmd := r.command("mktree", "--missing")
	cmd.Stdin = strings.NewReader(fmt.Sprintf("100644 blob %s\ta\n100644 blob %s\tlost\n100644 blob %s\tz\n", valid, missing, valid))
	tree, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	commit := git(t, r, "commit-tree", strings.TrimSpace(string(tree)), "-m", "incomplete")
	var visited bool
	err = Check(r.root, r.env, commit, func(_, _, _ string) error { visited = true; return nil })
	requireError(t, err, "cat-file")
	if visited || !strings.Contains(err.Error(), "lost") || !strings.Contains(err.Error(), missing) {
		t.Fatalf("missing blob was not identified: %v", err)
	}
	if paths, err := filepath.Glob(filepath.Join(r.root, ".git", "bbx-candidate-*")); err != nil || len(paths) != 0 {
		t.Fatalf("temporary evidence leaked: %v %v", paths, err)
	}
}

func TestInvalidBatchResponses(t *testing.T) {
	for _, tc := range []struct{ name, reply, reason string }{
		{"no header", "", "对象头"}, {"truncated header", "id blob 1", "对象头"},
		{"wrong order", "other blob 1\nx\n", "不匹配"}, {"wrong type", "id tree 1\nx\n", "不匹配"},
		{"missing", "id missing\n", "不匹配"}, {"negative", "id blob -1\n", "对象长度"},
		{"overflow", "id blob 9223372036854775808\n", "对象长度"}, {"text", "id blob x\n", "对象长度"},
		{"short payload", "id blob 8\nabc", "EOF"}, {"no delimiter", "id blob 1\nx", "换行"},
		{"wrong delimiter", "id blob 1\nx!", "换行"}, {"extra bytes", "id blob 0\n\nextra", "结束"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := readBatch(bufio.NewReader(strings.NewReader(tc.reply)), []blob{{"id", "data", 0644}}, t.TempDir())
			requireError(t, err, tc.reason)
		})
	}
}

func TestBatchCommandFailures(t *testing.T) {
	r := newRepo(t)
	dir := t.TempDir()
	conflict := r.command("cat-file", "--batch")
	conflict.Stdout = io.Discard
	if err := extractBatch(conflict, nil, dir); err == nil {
		t.Error("conflicting stdout accepted")
	}
	absent := r.command("cat-file", "--batch")
	absent.Dir = filepath.Join(r.root, "absent")
	requireError(t, extractBatch(absent, nil, dir), "git cat-file")
	bad := r.command("cat-file", "--invalid-batch-option")
	err := extractBatch(bad, nil, dir)
	var status *exec.ExitError
	if !errors.As(err, &status) || !strings.Contains(err.Error(), "git cat-file") {
		t.Errorf("lost process failure: %v", err)
	}
}
