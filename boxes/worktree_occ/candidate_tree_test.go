package worktree_occ

import (
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestOCCCandidateTreeContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Path, Body, Tree string
			Error            any
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_check_tree.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing reference tree")
	}
	for _, c := range f.Cases {
		repo := gitTestRepo(t)
		gitTestWrite(t, repo, c.Path, c.Body)
		gitTestLine(t, repo, "add", "--", c.Path)
		tree := gitTestLine(t, repo, "write-tree")
		if err := CheckTree(repo, tree); err != nil || c.Error != nil || tree != c.Tree {
			t.Fatalf("tree %q expected %q error %v", tree, c.Tree, err)
		}
		blob := gitTestLine(t, repo, "rev-parse", ":"+c.Path)
		for _, bad := range []struct {
			names []string
			code  string
		}{
			{[]string{"ß", "ss"}, "UNSAFE_TREE"},
			{[]string{".Task-Tmp"}, "UNSAFE_TREE"},
			{[]string{"~file"}, "Invalid repository-relative path"},
		} {
			input := ""
			for _, name := range bad.names {
				input += "100644 blob " + blob + "\t" + name + "\n"
			}
			result, err := RunGit(repo, GitOptions{Input: []byte(input)}, "mktree")
			if err != nil {
				t.Fatal(err)
			}
			err = CheckTree(repo, strings.TrimSpace(string(result.Stdout)))
			var failure *vocab.BbxError
			if err == nil || !(errors.As(err, &failure) && failure.Code == bad.code || strings.HasPrefix(err.Error(), bad.code)) {
				t.Fatalf("unsafe entries %v: %v", bad.names, err)
			}
		}
	}
}

func TestTemporaryIndex(t *testing.T) {
	repo := gitTestRepo(t)
	base := gitTestCommit(t, repo, "x", "v1")
	gitTestCommit(t, repo, "x", "v2")
	original := gitTestLine(t, repo, "write-tree")
	marker := errors.New("cancel")
	var index string
	work := t.TempDir()
	err := TemporaryIndex(repo, base, work, func(env map[string]string) error {
		index = env["GIT_INDEX_FILE"]
		got, err := RunGit(repo, GitOptions{Env: env}, "write-tree")
		if err != nil || strings.TrimSpace(string(got.Stdout)) != gitTestLine(t, repo, "rev-parse", base+"^{tree}") || env["GIT_WORK_TREE"] != work {
			t.Fatalf("temporary index: %s %v", got.Stdout, err)
		}
		return marker
	})
	if !errors.Is(err, marker) || index == "" || gitTestLine(t, repo, "write-tree") != original {
		t.Fatalf("index changed: %v", err)
	}
	if _, err := os.Stat(filepath.Dir(index)); !os.IsNotExist(err) {
		t.Fatalf("leaked index %s: %v", index, err)
	}
	if err := CheckTree(repo, "bad"); err == nil {
		t.Fatal("unknown tree")
	}
	if err := TemporaryIndex(repo, "bad", "", nil); err == nil {
		t.Fatal("unknown seed")
	}
	t.Setenv("TMPDIR", filepath.Join(repo, "missing"))
	if err := TemporaryIndex(repo, base, "", nil); err == nil {
		t.Fatal("missing temporary directory")
	}
}
