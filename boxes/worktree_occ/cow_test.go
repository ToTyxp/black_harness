package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/vocab"
)

func TestDiagnosticCowContract(t *testing.T) {
	repo, base := cowRepo(t, "main", "base")
	config := t.TempDir()
	_, s, err := Repository(repo, config)
	cowOK(t, err)
	child := ChildPath(s, "refs/heads/feat/delivery")
	cowGit(t, repo, "worktree", "add", "-b", "feat/delivery", child, base)
	var frozen struct {
		Cases []struct {
			Staged bool
			Code   string
		}
	}
	readGCFixture(t, "occdiagnostic", &frozen)
	writeGCFile(t, filepath.Join(child, "base.txt"), "local")
	if len(frozen.Cases) == 0 {
		t.Fatal("missing checkout cases")
	}
	for _, tc := range frozen.Cases {
		if tc.Staged {
			cowGit(t, child, "add", "base.txt")
		}
		_, close, err := CreateCowSandbox(child, config)
		var bbx *vocab.BbxError
		if close != nil || !errors.As(err, &bbx) || bbx.Code != tc.Code {
			t.Fatalf("staged=%t got %v", tc.Staged, err)
		}
	}
	tip := cowCommit(t, child, "delivery")
	main := cowCommit(t, repo, "main")
	handle, close, err := CreateCowSandbox(child, config)
	cowOK(t, err)
	cowOK(t, handle.MarkStopped())
	if cowGit(t, handle.Checkout, "rev-parse", "HEAD") != tip || cowGit(t, handle.Checkout, "rev-parse", vocab.MainRef) != main {
		t.Fatal("snapshot lost frozen refs")
	}
	if got := cowGit(t, handle.Checkout, "diff", "refs/heads/main...HEAD"); got != cowGit(t, child, "diff", "refs/heads/main...HEAD") {
		t.Fatalf("incorrect diff %q", got)
	}
	cowOK(t, close())
	cowExistence(t, handle.Checkout, false)
}

func TestDiagnosticCowErrors(t *testing.T) {
	repo, _ := cowRepo(t, "main", "base")
	config := t.TempDir()
	if _, _, err := CreateCowSandbox(filepath.Join(repo, "missing"), config); err == nil {
		t.Fatal("missing repository accepted")
	}
	_, s, err := Repository(repo, config)
	cowOK(t, err)
	bad := filepath.Join(repo, "file")
	writeGCFile(t, bad, "cache")
	t.Setenv("BBX_CACHE_DIR", bad)
	if _, _, err := CreateCowSandbox(repo, config); err == nil {
		t.Fatal("checkout preparation failure lost")
	}
	missing := filepath.Join(s.WorkspaceRoot, vocab.ChildWorktreesDir, "missing")
	if _, _, err := freezeCheckout(missing, s); err == nil {
		t.Fatal("missing child accepted")
	}
	broken := gcTestState(t)
	writeGCFile(t, broken.Root, "bad")
	if _, _, err := freezeCheckout(filepath.Join(broken.WorkspaceRoot, vocab.ChildWorktreesDir, "wt"), broken); err == nil {
		t.Fatal("unlocked checkout")
	}
	child := filepath.Join(s.WorkspaceRoot, vocab.ChildWorktreesDir, vocab.DelegationWorktreesDir, "task")
	cowGit(t, repo, "worktree", "add", "--detach", child, "HEAD")
	index := cowGit(t, child, "rev-parse", "--path-format=absolute", "--git-path", "index")
	cowOK(t, os.WriteFile(index, []byte("broken index"), 0600))
	if _, _, err := freezeCheckout(child, s); err == nil {
		t.Fatal("unreadable child accepted")
	}
}
