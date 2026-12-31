package worktree_occ

import (
	"errors"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestOCCDeliveryPortContract(t *testing.T) {
	data, err := ReadJSON("../../tests/fixtures/occdeliveryport.json")
	stateMust(t, err)
	e, repo := engineRepo(t)
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "review"
	before, err := e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	child, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || child == nil || !child.Registered {
		t.Fatal(child, err)
	}
	reviewPortCommit(t, child.ChildWT, "review\n")
	r, release, err := e.OpenBranchReview(repo, "task")
	stateMust(t, err)
	t.Cleanup(func() { stateMust(t, release()) })
	mode := "trunk_final"
	opts := worktree.CommitBranchReviewOptions{ReviewMode: &mode, FrozenObjectiveReviewed: true}
	_, err = e.CommitBranchReview(repo, r, map[string]any{"verdict": "PASS", "intent_aligned": true}, opts)
	stateMust(t, err)
	after, err := e.ActiveBranch(repo, "task")
	stateMust(t, err)
	for _, raw := range data["cases"].([]any) {
		row := rowMap(raw)
		view := after
		if row["additional"] == 1 {
			view = before
		}
		_, err = e.VerifiedDelivery(repo, view, string(r.HeadSHA))
		var domain *vocab.BbxError
		if !errors.As(err, &domain) || domain.Phase != row["phase"] || domain.Code != row["code"] {
			t.Fatalf("%+v want %+v", err, row)
		}
	}
	if _, err = e.VerifiedDelivery(filepath.Join(repo, "missing"), before, string(r.HeadSHA)); err == nil {
		t.Fatal("nonexistent repository accepted")
	}
}
