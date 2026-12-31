package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func deliveryBranch(t *testing.T, repo string, state *State, target, base, coordinator string) worktree.BranchInstanceSnapshot {
	t.Helper()
	c := snapshot.DefaultBranchContract()
	c.BaseRef = base
	c.Gate = "go test ./..."
	c.Goal = "Review"
	b, err := BranchConfigure(repo, state, target, c, worktree.BranchConfigureOptions{Coordinator: &coordinator})
	if err != nil {
		t.Fatalf("configure %s: %#v", target, err)
	}
	return b
}

func acceptDelivery(t *testing.T, state *State, branch worktree.BranchInstanceSnapshot, verified, base string) worktree.BranchInstanceSnapshot {
	t.Helper()
	mode := "trunk_final"
	record := worktree.BranchReviewRecord{Round: 1, ContractVersion: branch.ContractVersion, ReviewedSHA: vocab.CommitOID(verified), MainBaseSHA: vocab.CommitOID(base), BaseRef: vocab.MainRef, OutPath: "r1.json", Verdict: "PASS", IntentAligned: true, FrozenObjectiveReviewed: true, ReviewMode: &mode}
	branch.Reviews = []worktree.BranchReviewRecord{record}
	if err := SaveBranchSnapshot(state, branch, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	return branch
}

func TestVerifiedDeliveryContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_delivery.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Verified, Code, Message string }
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, _ := journalScenario(t)
	branch := deliveryBranch(t, repo, state, "refs/heads/feat/x", vocab.MainRef, "agy")
	for _, c := range f.Cases {
		if c.Verified == "$HEAD" {
			c.Verified = journalGit(t, repo, "rev-parse", "HEAD")
		}
		_, err := VerifiedDelivery(repo, state, branch, c.Verified)
		journalError(t, err, c.Code)
		if err.Error() != c.Message {
			t.Fatalf("want %q got %#v", c.Message, err)
		}
	}
}

func TestDeliveryNewReview(t *testing.T) {
	repo, state, _ := journalScenario(t)
	const target = "refs/heads/feat/x"
	branch := deliveryBranch(t, repo, state, target, vocab.MainRef, "agy")
	base := journalGit(t, repo, "rev-parse", "HEAD")
	wt := ChildPath(state, target)
	tip := replayCommit(t, wt, "new", "land")
	_, err := VerifiedDelivery(repo, state, branch, base)
	journalError(t, err, "CHILD_SHA_MISMATCH")
	_, err = requireDeliveryReview(repo, branch, tip, base)
	journalError(t, err, "DELIVERY_REVIEW_REQUIRED")
	approved := acceptDelivery(t, state, branch, tip, base)
	review, err := VerifiedDelivery(repo, state, branch, tip)
	if err != nil || review == nil || review.ReviewedSHA != vocab.CommitOID(tip) {
		t.Fatalf("new review %#v %#v", review, err)
	}
	_, err = VerifiedDelivery(repo, state, approved, tip)
	journalError(t, err, "NEW_REVIEW_REQUIRED")
	stale := branch
	stale.ContractVersion++
	_, err = VerifiedDelivery(repo, state, stale, tip)
	journalError(t, err, "BRANCH_INSTANCE_MISMATCH")
	if err := os.WriteFile(filepath.Join(wt, "dirty"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := VerifiedDelivery(repo, state, branch, tip); err == nil {
		t.Fatal("accepted dirty child")
	}
	if err := os.Remove(filepath.Join(wt, "dirty")); err != nil {
		t.Fatal(err)
	}
	sub := deliveryBranch(t, repo, state, "refs/heads/feat/sub", target, "agy")
	if v, err := VerifiedDelivery(repo, state, sub, tip); err != nil || v != nil {
		t.Fatalf("sub %v %v", v, err)
	}
	_, err = VerifiedDelivery(filepath.Join(repo, "absent"), state, branch, tip)
	journalError(t, err, "GIT_FAILED")
	journalGit(t, repo, "branch", "alternate", base)
	journalGit(t, repo, "symbolic-ref", vocab.MainRef, "refs/heads/alternate")
	_, err = VerifiedDelivery(repo, state, branch, tip)
	journalError(t, err, "SYMBOLIC_REF_DENY")
	journalGit(t, repo, "update-ref", "--no-deref", vocab.MainRef, base)
	_, err = requireDeliveryReview(filepath.Join(repo, "absent"), approved, tip, base)
	if err == nil {
		t.Fatal("review ignored repository error")
	}
	journalGit(t, repo, "worktree", "remove", wt)
	_, err = VerifiedDelivery(repo, state, branch, tip)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
}

func TestDeliveryErrors(t *testing.T) {
	repo, state, j := journalScenario(t)
	tip := j.Record["verified_sha"].(string)
	b := snapshot.NewBranchInstanceSnapshot("main", "i")
	if _, err := VerifiedDelivery(repo, state, b, tip); err == nil {
		t.Fatal("accepted main")
	}
	b.TargetRef = "refs/heads/feat/unknown"
	_, err := VerifiedDelivery(repo, state, b, tip)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	_, err = VerifiedDelivery(repo, NewState(filepath.Join(repo, "file"), ""), b, tip)
	if err == nil {
		t.Fatal("invalid state accepted")
	}
	b.TargetRef = "refs/heads/feat/x--dep-y"
	if _, err := VerifiedDelivery(repo, state, b, tip); err == nil {
		t.Fatal("missing delegation")
	}
	dir, err := state.Subdir(vocab.RunLocksSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, filepath.Join(dir, "bad.json"), []any{})
	if _, err := VerifiedDelivery(repo, state, b, tip); err == nil {
		t.Fatal("corrupt run ignored")
	}
}
