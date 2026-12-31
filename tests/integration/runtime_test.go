package integration

import (
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/ports/worktree"
	"errors"
	"testing"
)

type mergedBranch struct{ worktree.WorktreeOccPort }

func (mergedBranch) MergeMain(repo, branch, sha string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	if confirmed, err := confirm(worktree.MergeConfirmation{Branch: branch}); err != nil || !confirmed {
		return worktree.MergeReceipt{}, errors.New("not confirmed")
	}
	return worktree.MergeReceipt{InstanceID: "trunk"}, nil
}
func (mergedBranch) GC(repo string, apply bool, ids []string) (map[string]any, error) {
	return nil, errors.New("cleanup failed")
}
func TestCleanupEventAfterMerge(t *testing.T) {
	dir := t.TempDir()
	rt := container.RuntimeContainer{Ledger: ledger.New(dir), OCC: mergedBranch{}}
	receipt, err := rt.MergeMain(dir, "feat/one", "oid", true, func(m worktree.MergeConfirmation) (bool, error) { return m.Branch == "feat/one", nil })
	if err != nil || receipt.InstanceID != "trunk" {
		t.Fatal(receipt, err)
	}
	stats, err := ledger.New(dir).SummarizeRecent("", 2)
	if err != nil || stats.AnomalyCount != 1 || stats.TotalEvents != 1 {
		t.Fatal(stats, err)
	}
}
