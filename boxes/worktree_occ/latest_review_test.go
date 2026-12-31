package worktree_occ

import (
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
)

// A fixed report exercises deterministic archiving and status only.
func TestOCCLatestReviewContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occlatestreview.json")
	stateMust(t, err)
	e, repo := engineRepo(t)
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "review"
	_, err = e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	child, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || child == nil || !child.Registered {
		t.Fatal(child, err)
	}
	reviewPortCommit(t, child.ChildWT, "review\n")
	r, release, err := e.OpenBranchReview(repo, "task")
	stateMust(t, err)
	t.Cleanup(func() { stateMust(t, release()) })
	record, err := e.CommitBranchReview(repo, r, map[string]any{"verdict": "PASS", "intent_aligned": true}, worktree.CommitBranchReviewOptions{})
	stateMust(t, err)
	history := false
	result, err := e.Status(repo, worktree.StatusOptions{IncludeHistory: &history})
	stateMust(t, err)
	actual := rowMap(result["branches"].([]any)[0])["latest_review"]
	want := rowMap(rowMap(f["cases"].([]any)[0])["latest_review"])
	want["reviewed_sha"] = string(r.HeadSHA)
	want["main_base_sha"] = string(r.MainBaseSHA)
	want["out_path"] = record.OutPath
	if record.OutPath == "" || !reflect.DeepEqual(actual, want) {
		t.Fatalf("latest review %#v, want %#v", actual, want)
	}
}
