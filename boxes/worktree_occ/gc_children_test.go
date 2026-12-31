package worktree_occ

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestGCChildrenContract(t *testing.T) {
	repo, head := cowRepo(t, "main", "base")
	state := gcTestState(t)
	var sample struct {
		Cases []struct {
			Name   string
			Remove bool
		}
	}
	readGCFixture(t, "occgcchildren", &sample)
	root := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir)
	for _, tc := range sample.Cases {
		dir := filepath.Join(root, tc.Name)
		cowGit(t, repo, "worktree", "add", "--detach", dir, head)
		switch tc.Name {
		case "dirty":
			writeGCFile(t, filepath.Join(dir, "untracked"), "user data")
		case "missing":
			cowOK(t, os.RemoveAll(dir))
		case "locked":
			cowGit(t, repo, "worktree", "lock", dir)
		}
	}
	trees, err := Worktrees(repo)
	cowOK(t, err)
	preview := newGCReport()
	cowOK(t, preview.collectChildren(repo, state, gcOwnership{}, nil, trees, false))
	if len(preview["children"].([]any)) != 3 || len(preview["removed_children"].([]string)) != 0 {
		t.Fatal(preview)
	}
	out := newGCReport()
	cowOK(t, out.collectChildren(repo, state, gcOwnership{}, nil, trees, true))
	left, err := Worktrees(repo)
	cowOK(t, err)
	known := map[string]bool{}
	for _, entry := range left {
		known[entry.Path] = true
	}
	for _, tc := range sample.Cases {
		if known[filepath.Join(root, tc.Name)] == tc.Remove {
			t.Errorf("unexpected child %s in %v", tc.Name, left)
		}
	}
	if !known[repo] || len(out["removed_children"].([]string)) != 2 {
		t.Fatal(out)
	}
}

func TestGCReservedChildren(t *testing.T) {
	repo, head := cowRepo(t, "main", "base")
	state := gcTestState(t)
	const target = "refs/heads/feat/parent"
	owned := ChildPath(state, target)
	cowGit(t, repo, "worktree", "add", "--detach", owned, head)
	trees, err := Worktrees(repo)
	cowOK(t, err)
	out := newGCReport()
	v := gcOwnership{snapshots: []worktree.BranchInstanceSnapshot{{TargetRef: target}}}
	cowOK(t, out.collectChildren(repo, state, v, nil, trees, true))
	if len(out["children"].([]any)) != 0 {
		t.Fatalf("reserved child offered for collection: %v", out)
	}
	cowExistence(t, owned, true)
	missing := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir, "missing")
	if err := out.collectChildren(repo, state, v, nil, []WorktreeEntry{{Path: missing}}, true); err == nil {
		t.Fatal("unregistered removal ignored")
	}
	link := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir, "link")
	cowOK(t, os.MkdirAll(filepath.Dir(link), 0700))
	cowOK(t, os.Symlink(owned, link))
	if can, err := reclaimableChild(repo, link); err != nil || can {
		t.Fatalf("link %v: %v", can, err)
	}
	empty := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir, "broken")
	cowOK(t, os.MkdirAll(empty, 0700))
	cowGit(t, empty, "init", "--template=", "-q")
	if err := out.collectChildren(repo, state, v, nil, []WorktreeEntry{{Path: empty}}, false); err == nil {
		t.Fatal("missing child HEAD accepted")
	}
}

func TestGCUnanchoredChild(t *testing.T) {
	repo, _ := cowRepo(t, "main", "base")
	oid := cowGit(t, repo, "-c", "user.name=test", "-c", "user.email=x@example.invalid", "commit-tree", "HEAD^{tree}", "-m", "unanchored")
	child := filepath.Join(t.TempDir(), "child")
	cowGit(t, repo, "worktree", "add", "--detach", child, oid)
	index := cowGit(t, child, "rev-parse", "--path-format=absolute", "--git-path", "index")
	cowOK(t, os.WriteFile(index, []byte("invalid"), 0600))
	if ok, err := reclaimableChild(repo, child); ok || err != nil {
		t.Fatalf("unanchored child was examined: %t %v", ok, err)
	}
}
