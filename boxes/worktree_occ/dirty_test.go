package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func gitTestWrite(t *testing.T, repo, name, body string) {
	t.Helper()
	file := filepath.Join(repo, name)
	if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestOCCDirtyContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Worker, Clean bool
			Limit         int
			Dirty         [2]json.RawMessage
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_dirty.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing original worktree sample")
	}
	repo := gitTestRepo(t)
	gitTestCommit(t, repo, ".gitignore", "build/\n")
	base := gitTestCommit(t, repo, "file", "base")
	for _, name := range []string{"build/bin", ".task-tmp/x", ".jj/x", "new/item", "a"} {
		gitTestWrite(t, repo, name, "")
	}
	gitTestWrite(t, repo, "file", "modified")
	for _, c := range f.Cases {
		var paths []string
		var count int
		if err := json.Unmarshal(c.Dirty[0], &paths); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(c.Dirty[1], &count); err != nil {
			t.Fatal(err)
		}
		if clean, err := Clean(repo, base, c.Worker); err != nil || clean != c.Clean {
			t.Fatalf("clean=%v err=%v", clean, err)
		}
		got, n, err := DirtyPaths(repo, "", c.Worker, c.Limit)
		if err != nil || n != count || !slices.Equal(got, paths) {
			t.Errorf("worker=%v: got %v, %d, %v; expected %v, %d", c.Worker, got, n, err, paths, count)
		}
	}
}

func TestCleanWorker(t *testing.T) {
	repo := gitTestRepo(t)
	if _, err := Clean(repo, "", true); err == nil {
		t.Fatal("unborn HEAD")
	}
	first := gitTestCommit(t, repo, ".gitignore", "build/\n")
	tip := gitTestCommit(t, repo, "main.go", "old")
	for _, tc := range []struct {
		expected      string
		worker, clean bool
	}{{"", true, true}, {tip, false, true}, {first, false, false}} {
		if ok, err := Clean(repo, tc.expected, tc.worker); err != nil || ok != tc.clean {
			t.Errorf("expected %+v: %v,%v", tc, ok, err)
		}
	}
	gitTestWrite(t, repo, "build/bin", "out")
	if ok, err := Clean(repo, tip, true); err != nil || !ok {
		t.Fatalf("trusted output: %v %v", ok, err)
	}
	gitTestWrite(t, repo, ".git/info/exclude", "local\n")
	gitTestWrite(t, repo, "local", "ignored")
	if ok, err := Clean(repo, tip, true); err != nil || ok {
		t.Fatalf("ignored output: %v %v", ok, err)
	}
	gitTestWrite(t, repo, ".gitignore", "build/\nmore\n")
	if ok, err := Clean(repo, tip, false); err != nil || ok {
		t.Fatalf("tracked edit: %v %v", ok, err)
	}
	paths, _, err := DirtyPaths(repo, tip, true, -1)
	if err != nil || !slices.Contains(paths, "build/") || !slices.Contains(paths, "local") {
		t.Fatalf("changed rules: %v %v", paths, err)
	}
	gitTestLine(t, repo, "update-index", "--assume-unchanged", "main.go")
	if ok, err := Clean(repo, "", true); err != nil || ok {
		t.Fatalf("hidden tracked file: %v %v", ok, err)
	}
	if paths, _, err := DirtyPaths(repo, tip, false, -1); err != nil || !slices.Contains(paths, "main.go") {
		t.Fatalf("hidden path: %v %v", paths, err)
	}
	if _, err := untrustedIgnored(repo, "missing", nil); err == nil {
		t.Fatal("unknown tip")
	}
}

func TestDirtyFailures(t *testing.T) {
	repo := gitTestRepo(t)
	gitTestCommit(t, repo, "file", "test")
	missing := filepath.Join(repo, "missing")
	for _, tc := range []struct{ repo, tip string }{{missing, ""}, {missing, "HEAD"}, {repo, "bad"}} {
		if _, _, err := DirtyPaths(tc.repo, tc.tip, true, 0); err == nil {
			t.Errorf("expected git error: %+v", tc)
		}
	}
	if _, _, err := dirtySample(missing, "HEAD", false, nil, 1); err == nil {
		t.Fatal("untracked failure lost")
	}
	if _, err := matchIgnores(missing, []string{"a"}, nil); err == nil {
		t.Fatal("check-ignore failure lost")
	}
	paths := map[string]bool{}
	foldDirectories(paths, []string{"root/child", "root/", "root2"})
	if len(paths) != 2 || !paths["root/"] || !paths["root2"] {
		t.Fatalf("folded: %v", paths)
	}
	oid := gitTestLine(t, repo, "rev-parse", "HEAD:file")
	index := "100644 " + oid + " 2\tfile\n100644 " + oid + " 3\tfile\n"
	_, err := RunGit(repo, GitOptions{Input: []byte(index)}, "update-index", "--index-info")
	if err != nil {
		t.Fatal(err)
	}
	if staged := gitTestLine(t, repo, "ls-files", "--unmerged"); !strings.Contains(staged, "file") {
		t.Fatalf("missing stages: %v", staged)
	}
	if ok, err := Clean(repo, "", true); err != nil || ok {
		t.Fatalf("unmerged stage: %v %v", ok, err)
	}
}
