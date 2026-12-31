package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func mergeScenario(t *testing.T, coordinator string) (string, *State, worktree.BranchInstanceSnapshot, string) {
	t.Helper()
	repo, _, _, _, _ := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	state.ConfigDir = t.TempDir()
	b := deliveryBranch(t, repo, state, "refs/heads/feat/x", vocab.MainRef, coordinator)
	return repo, state, b, journalGit(t, repo, "rev-parse", "HEAD")
}

func reviewForMerge(t *testing.T, coordinator string) (string, *State, worktree.BranchInstanceSnapshot, string) {
	t.Helper()
	repo, state, b, base := mergeScenario(t, coordinator)
	tip := replayCommit(t, ChildPath(state, string(b.TargetRef)), "new.txt", "delivery")
	return repo, state, acceptDelivery(t, state, b, tip, base), tip
}

func TestMergeContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_merge.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Branch, Code string
			Subbranch    bool
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, _, tip := mergeScenario(t, "agy")
	for _, c := range f.Cases {
		if c.Subbranch {
			_, err = MergeBranch(repo, state, c.Branch, tip, false)
		} else {
			_, err = Merge(repo, state, c.Branch, tip, false, nil)
		}
		journalError(t, err, c.Code)
	}
	if _, err := Merge(repo, state, "main", tip, false, nil); err == nil {
		t.Fatal("main target")
	}
	_, err = Merge(repo, state, "feat/x", "invalid", false, nil)
	journalError(t, err, "BAD_COMMIT_OID")
	_, err = Takeover(repo, state, "feat/x", tip)
	journalError(t, err, "DELEGATION_NOT_FOUND")
}

func TestMainMergeAndCleanup(t *testing.T) {
	repo, state, b, tip := reviewForMerge(t, "agy")
	target := string(b.TargetRef)
	for _, cleanup := range []bool{false, true, true} {
		receipt, err := Merge(repo, state, target, tip, cleanup, nil)
		if err != nil || receipt.InstanceID != b.InstanceID || receipt.MainAfter != vocab.CommitOID(tip) {
			t.Fatalf("cleanup=%t receipt=%+v %#v", cleanup, receipt, err)
		}
		if head := journalGit(t, repo, "rev-parse", "HEAD"); head != tip {
			t.Fatal("main unchanged", head)
		}
		existsJournal(t, receipt.MergeRecord, true)
		existsJournal(t, historyPath(receipt.MergeRecord), true)
		existsJournal(t, ChildPath(state, target), !cleanup)
	}
}

func TestMainMergeConfirmation(t *testing.T) {
	repo, state, b, tip := reviewForMerge(t, "codex")
	target := string(b.TargetRef)
	_, err := Merge(repo, state, target, tip, false, nil)
	journalError(t, err, "MERGE_CONFIRMATION_REQUIRED")
	sentinel := errors.New("cancelled")
	_, err = Merge(repo, state, target, tip, false, func(worktree.MergeConfirmation) (bool, error) { return false, sentinel })
	if !errors.Is(err, sentinel) {
		t.Fatal(err)
	}
	calls := 0
	receipt, err := Merge(repo, state, target, tip, false, func(q worktree.MergeConfirmation) (bool, error) {
		calls++
		if q.VerifiedSHA != vocab.CommitOID(tip) || q.Branch != "feat/x" || q.InstanceID != b.InstanceID {
			t.Fatalf("prompt %+v", q)
		}
		return true, nil
	})
	if err != nil || calls != 1 || receipt.MainAfter != vocab.CommitOID(tip) {
		t.Fatalf("confirmation %d %#v %#v", calls, receipt, err)
	}
}

func TestChildToParent(t *testing.T) {
	repo, state, parent, base := mergeScenario(t, "agy")
	const target = "refs/heads/feat/sub"
	cfg := snapshot.DefaultBranchContract()
	cfg.BaseRef = string(parent.TargetRef)
	cfg.Gate = "go version"
	child, err := BranchConfigure(repo, state, target, cfg, worktree.BranchConfigureOptions{})
	if err != nil {
		t.Fatal(err)
	}
	tip := replayCommit(t, ChildPath(state, target), "sub.txt", "value")
	receipt, err := MergeBranch(repo, state, target, tip, false)
	if err != nil || receipt.MainAfter != vocab.CommitOID(tip) || receipt.ParentInstanceID == nil || *receipt.ParentInstanceID != parent.InstanceID || receipt.MergedChild == nil || receipt.MergedChild.InstanceID != child.InstanceID {
		t.Fatalf("sub %v %#v", receipt, err)
	}
	if got := journalGit(t, repo, "rev-parse", "HEAD"); got != base {
		t.Fatalf("changed main %s", got)
	}
}
