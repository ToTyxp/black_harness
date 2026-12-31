package worktree_occ

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func aheadCommits(t *testing.T, initial, next string) (repo, old, tip string) {
	t.Helper()
	repo = gitTestRepo(t)
	old = gitTestCommit(t, repo, "file", initial)
	gitTestLine(t, repo, "switch", "-qc", "ahead")
	tip = gitTestCommit(t, repo, "file", next)
	gitTestLine(t, repo, "switch", "-q", "main")
	return
}

func TestOCCAdvanceContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Branch, Initial, Next, Contents string
			Published, Clean                bool
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_advance.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing original checkout CAS")
	}
	for _, tc := range f.Cases {
		repo, old, tip := aheadCommits(t, tc.Initial, tc.Next)
		ref := tc.Branch
		verify := [][2]string{{"refs/heads/ahead", tip}}
		called := false
		err := Advance(repo, ref, old, tip, AdvanceOptions{RequireCheckout: true, Verify: verify, Record: func() error {
			called = true
			if got, err := RefOID(repo, ref); err != nil || got != old {
				t.Fatal("ref moved before journal")
			}
			if _, err := Git(repo, "update-ref", ref, tip, old); err == nil {
				t.Fatal("exclusive CAS lock missing")
			}
			return nil
		}})
		if err != nil || !called {
			t.Fatalf("publish: %v", err)
		}
		if head, err := Head(repo); err != nil || (head == tip) != tc.Published {
			t.Fatalf("head: %v %v", head, err)
		}
		if clean, err := Clean(repo, tip, false); err != nil || clean != tc.Clean {
			t.Fatalf("clean: %v %v", clean, err)
		}
		if data, err := os.ReadFile(filepath.Join(repo, "file")); err != nil || string(data) != tc.Contents {
			t.Fatalf("checkout: %q %v", data, err)
		}
		requireCheckoutError(t, Advance(repo, ref, tip, old, AdvanceOptions{}), "NON_FAST_FORWARD")
		requireCheckoutError(t, Advance(repo, ref, old, tip, AdvanceOptions{}), "BRANCH_CAS_FAILED")
		if err := Advance(repo, ref, tip, "bad-oid", AdvanceOptions{}); err == nil {
			t.Fatal("unknown tip accepted")
		}
		if err := Advance(repo+"/missing", ref, tip, old, AdvanceOptions{}); err == nil {
			t.Fatal("missing repository")
		}
	}
}

func TestAdvanceRestoreAndAbort(t *testing.T) {
	repo, old, tip := aheadCommits(t, "old", "tip")
	ref := vocab.MainRef
	marker := errors.New("journal failed")
	err := Advance(repo, ref, old, tip, AdvanceOptions{Record: func() error { return marker }})
	if !errors.Is(err, marker) {
		t.Fatalf("journal error: %v", err)
	}
	if got, err := Head(repo); err != nil || got != old {
		t.Fatalf("published without journal: %s %v", got, err)
	}
	requireCheckoutError(t, Advance(repo, ref, old, tip, AdvanceOptions{Verify: [][2]string{{"refs/heads/ahead", old}}}), "BRANCH_CAS_FAILED")
	gitTestLine(t, repo, "branch", "other", old)
	requireCheckoutError(t, Advance(repo, "refs/heads/other", old, tip, AdvanceOptions{RequireCheckout: true}), "WORKTREE_MISMATCH")
	if err := Advance(repo, "refs/heads/other", old, tip, AdvanceOptions{}); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "read-tree", "-m", "-u", old, tip)
	if err := RestoreCheckout(repo, repo, ref, old, tip); err != nil {
		t.Fatal(err)
	}
	if ok, err := Clean(repo, old, false); err != nil || !ok {
		t.Fatal("checkout not restored")
	}
	gitTestWrite(t, repo, "untracked", "local")
	requireCheckoutError(t, RestoreCheckout(repo, repo, ref, old, tip), "DIRTY_WORKTREE")
	requireCheckoutError(t, Advance(repo, ref, old, tip, AdvanceOptions{}), "DIRTY_WORKTREE")
}

func TestAdvanceTransactionErrors(t *testing.T) {
	repo, old, tip := aheadCommits(t, "old", "tip")
	ctx := context.Background()
	cmd := gitProcess(ctx, repo, nil, "status")
	cmd.Stdin = strings.NewReader("")
	if err := refTransaction(cmd, "ref", "", nil); err == nil {
		t.Fatal("bad stdin")
	}
	cmd = gitProcess(ctx, repo, nil, "status")
	cmd.Stdout = io.Discard
	if err := refTransaction(cmd, "ref", "", nil); err == nil {
		t.Fatal("bad stdout")
	}
	requireCheckoutError(t, refTransaction(gitProcess(ctx, repo, nil, "status"), "ref", "", nil), "BRANCH_CAS_FAILED")
	lock := filepath.Join(repo, ".git/index.lock")
	gitTestWrite(t, repo, ".git/index.lock", "busy")
	if err := Advance(repo, vocab.MainRef, old, tip, AdvanceOptions{}); err == nil {
		t.Fatal("index contention lost")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "read-tree", "-m", "-u", old, tip)
	gitTestWrite(t, repo, ".git/index.lock", "busy")
	if err := RestoreCheckout(repo, repo, vocab.MainRef, old, tip); err == nil {
		t.Fatal("dirty index restore")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	if err := preparedTransaction(repo, "ref", "", nil); err == nil {
		t.Fatal("git unavailable")
	}
}

func TestAdvanceFailedCommit(t *testing.T) {
	repo, old, tip := aheadCommits(t, "old", "tip")
	marker := errors.New("commit failed")
	fail := func(cmd, response string) error {
		if cmd != "commit\n" || response != "commit: ok" {
			t.Errorf("unexpected request %q %q", cmd, response)
		}
		return marker
	}
	err := publishCheckout(repo, repo, vocab.MainRef, old, tip, AdvanceOptions{}, fail)
	if !errors.Is(err, marker) {
		t.Fatal(err)
	}
	if ok, err := Clean(repo, old, false); err != nil || !ok {
		t.Fatal("failed to roll back checkout")
	}
	err = publishCheckout(repo+"/missing", repo, vocab.MainRef, old, tip, AdvanceOptions{}, fail)
	requireGitError(t, err, "GIT_FAILED")
	gitTestWrite(t, repo, ".git/index.lock", "busy")
	err = publishCheckout(repo, repo, vocab.MainRef, old, tip, AdvanceOptions{Recovering: true}, fail)
	requireGitError(t, err, "GIT_FAILED")
}
