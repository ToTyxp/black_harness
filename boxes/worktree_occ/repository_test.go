package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func TestOCCRepositoryContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Primary, Common, State, Workspace, Config string
			Created                                   bool
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_repository.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing repository oracle")
	}
	for _, c := range f.Cases {
		root := runtimeenv.ResolveCanonicalPath(t.TempDir())
		repo := filepath.Join(root, "repo")
		if err := os.Mkdir(repo, 0700); err != nil {
			t.Fatal(err)
		}
		gitTestLine(t, repo, "init", "-q", "-b", "main")
		primary, s, err := Repository(repo, filepath.Join(root, "config"))
		if err != nil {
			t.Fatal(err)
		}
		if primary != filepath.Join(root, c.Primary) || s.Primary != primary || s.Common != filepath.Join(root, c.Common) || s.Root != filepath.Join(root, c.State) || s.ConfigDir != filepath.Join(root, c.Config) || s.WorkspaceRoot != filepath.Join(root, c.Workspace+pathWorkspaceID(s.Common)) {
			t.Fatalf("repository %+v", s)
		}
		if _, err := os.Stat(s.WorkspaceRoot); (!os.IsNotExist(err)) != c.Created {
			t.Fatalf("unexpected workspace: %v", err)
		}
		if _, s, err := Repository(repo, ""); err != nil || s.ConfigDir != runtimeenv.ResolveConfigDir(nil) {
			t.Fatalf("default config %v %v", s, err)
		}
	}
}

func TestRepositoryID(t *testing.T) {
	repo := gitTestRepo(t)
	common := filepath.Join(repo, ".git")
	root := filepath.Join(common, "bbx")
	id := filepath.Join(root, vocab.WorkspaceIDFile)
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(id, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := WorkspaceID(common); err == nil {
		t.Fatal("directory ID accepted")
	}
	if err := os.Remove(id); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("missing", id); err != nil {
		t.Fatal(err)
	}
	if _, err := WorkspaceID(common); err == nil {
		t.Fatal("link ID accepted")
	}
	if err := os.Remove(id); err != nil {
		t.Fatal(err)
	}
	gitTestWrite(t, root, vocab.WorkspaceIDFile, strings.Repeat("a", 65))
	if _, _, err := Repository(repo, ""); err == nil {
		t.Fatal("overlong ID accepted")
	}
	key := "workspace-key-123"
	gitTestWrite(t, root, vocab.WorkspaceIDFile, key+"\n")
	_, s, err := Repository(repo, "")
	if err != nil || filepath.Base(s.WorkspaceRoot) != vocab.WorktreeRootPrefix+key {
		t.Fatalf("identity %v %v", s, err)
	}
	gitTestWrite(t, s.WorkspaceRoot, "occupied", "x")
	if _, _, err := Repository(repo, ""); err == nil {
		t.Fatal("copied identity claimed occupied root")
	}
	if err := os.Chmod(s.WorkspaceRoot, 0100); err != nil {
		t.Fatal(err)
	}
	_, _, _, err = CheckWorkspaceBinding(s, key)
	if restore := os.Chmod(s.WorkspaceRoot, 0700); restore != nil {
		t.Fatal(restore)
	}
	if err == nil {
		t.Fatal("unreadable root")
	}
	gitTestWrite(t, s.WorkspaceRoot, vocab.WorkspaceBindingFile, "{")
	if _, _, _, err := CheckWorkspaceBinding(s, key); err == nil {
		t.Fatal("corrupt binding ignored")
	}
}

func TestRepositoryBinding(t *testing.T) {
	repo := gitTestRepo(t)
	_, s, err := Repository(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	key := pathWorkspaceID(s.Common)
	path, record, expected, err := CheckWorkspaceBinding(s, key)
	if err != nil || record != nil {
		t.Fatalf("expected unbound root %v %v", record, err)
	}
	if err := os.Mkdir(s.WorkspaceRoot, 0700); err != nil {
		t.Fatal(err)
	}
	if err := WriteJSON(path, expected); err != nil {
		t.Fatal(err)
	}
	if _, _, err := Repository(repo, ""); err != nil {
		t.Fatal(err)
	}
	for k, v := range map[string]any{"common_git": "relative", "common_ino": 0, "extra": true} {
		old, had := expected[k]
		expected[k] = v
		if err := WriteJSON(path, expected); err != nil {
			t.Fatal(err)
		}
		if _, _, _, err := CheckWorkspaceBinding(s, key); err == nil {
			t.Fatalf("owner mismatch %s", k)
		}
		if had {
			expected[k] = old
		} else {
			delete(expected, k)
		}
	}
	expected["common_git"] = t.TempDir()
	if err := WriteJSON(path, expected); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := CheckWorkspaceBinding(s, key); err == nil {
		t.Fatal("live owner lost")
	}
}

func TestRepositoryMissing(t *testing.T) {
	dir := t.TempDir()
	missing := filepath.Join(dir, "missing")
	if _, _, err := Repository(missing, ""); err == nil {
		t.Fatal("missing repo")
	}
	if _, _, err := resolveRepository(missing, dir, ""); err == nil {
		t.Fatal("missing worktree list")
	}
	if _, _, err := bindRepository(nil, dir, ""); err == nil {
		t.Fatal("missing primary")
	}
	if _, _, _, err := CheckWorkspaceBinding(NewState(missing, dir), ""); err == nil {
		t.Fatal("missing common directory")
	}
	gitTestWrite(t, dir, "bbx", "file")
	if _, err := WorkspaceID(dir); err == nil {
		t.Fatal("bad record root")
	}
	if _, _, _, err := CheckWorkspaceBinding(NewState(dir, filepath.Join(dir, "bbx")), ""); err == nil {
		t.Fatal("bad workspace root")
	}
}
