package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func requireCheckoutError(t *testing.T, err error, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != code || failure.Phase != "land" {
		t.Fatalf("expected land/%s got %#v", code, err)
	}
}

func TestOCCCheckoutContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct{ Target, Child, Worker string }
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_checkout.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing frozen checkout paths")
	}
	s := NewState("/repo/.git", "/workspace")
	for _, c := range f.Cases {
		if ChildPath(s, c.Target) != c.Child || WorkerPath(s, "r1", "s1") != c.Worker {
			t.Errorf("path mismatch: %+v", c)
		}
	}
	repo := gitTestRepo(t)
	gitTestCommit(t, repo, "a", "v1")
	s = NewState(filepath.Join(repo, ".git"), runtimeenv.ResolveCanonicalPath(t.TempDir()))
	const target = "refs/heads/topic"
	child := ChildPath(s, target)
	if got, err := RegisteredChild(repo, s, target); err != nil || got != "" {
		t.Fatalf("unexpected child %q %v", got, err)
	}
	gitTestLine(t, repo, "worktree", "add", "--quiet", "-b", "topic", child)
	if _, err := RegisteredChild(repo+"/missing", s, target); err == nil {
		t.Fatal("missing git repository")
	}
	if got, err := RegisteredChild(repo, s, target); err != nil || got != child {
		t.Fatalf("registration %q %v", got, err)
	}
	if got, err := CheckoutForUpdate(repo, target, true); err != nil || got != child {
		t.Fatalf("checkout %q %v", got, err)
	}
	gitTestLine(t, repo, "worktree", "add", "--quiet", "--force", t.TempDir(), "topic")
	if got, err := RegisteredChild(repo, s, target); err != nil || got != "" {
		t.Fatalf("duplicate child: %q %v", got, err)
	}
	_, err = CheckoutForUpdate(repo, target, false)
	requireCheckoutError(t, err, "WORKTREE_MISMATCH")
	if got, err := CheckoutForUpdate(repo, "missing", false); got != "" || err != nil {
		t.Fatalf("missing: %s %v", got, err)
	}
	if _, err := CheckoutForUpdate(repo+"/missing", target, true); err == nil {
		t.Fatal("missing Git repo")
	}
}

func TestPreparedCheckout(t *testing.T) {
	repo := gitTestRepo(t)
	old := gitTestCommit(t, repo, "a", "v1")
	tip := gitTestCommit(t, repo, "a", "v2")
	if _, err := NeedsCheckoutUpdate(repo+"/missing", vocab.MainRef, old, tip, true); err == nil {
		t.Fatal("missing checkout")
	}
	_, err := NeedsCheckoutUpdate(repo, "wrong", old, tip, true)
	requireCheckoutError(t, err, "WORKTREE_MISMATCH")
	if need, err := NeedsCheckoutUpdate(repo, vocab.MainRef, tip, old, false); err != nil || !need {
		t.Fatalf("expected update: %v %v", need, err)
	}
	if need, err := NeedsCheckoutUpdate(repo, vocab.MainRef, old, tip, true); err != nil || need {
		t.Fatalf("already prepared: %v %v", need, err)
	}
	gitTestWrite(t, repo, "a", "new")
	_, err = NeedsCheckoutUpdate(repo, vocab.MainRef, old, tip, true)
	requireCheckoutError(t, err, "DIRTY_WORKTREE")
}
