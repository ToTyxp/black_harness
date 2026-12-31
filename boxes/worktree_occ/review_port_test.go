package worktree_occ

import (
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func reviewPortCommit(t *testing.T, dir, content string) {
	t.Helper()
	stateMust(t, os.WriteFile(filepath.Join(dir, "README.md"), []byte(content), 0600))
	for _, args := range [][]string{{"add", "README.md"}, {"-c", "user.name=Review", "-c", "user.email=review@example.org", "commit", "-qm", "docs(task):记录验收样例"}} {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "TMPDIR=" + os.TempDir(), "HOME=" + dir, "GIT_CONFIG_NOSYSTEM=1"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v %v %s", args, err, out)
		}
	}
}

func TestOCCReviewPortContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occreviewport.json")
	stateMust(t, err)
	e, repo := engineRepo(t)
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "review"
	branch, err := e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	child, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || child == nil || !child.Registered {
		t.Fatal(child, err)
	}
	reviewPortCommit(t, child.ChildWT, "review\n")
	r, closeReview, err := e.OpenBranchReview(repo, "task")
	stateMust(t, err)
	t.Cleanup(func() { stateMust(t, closeReview()) })
	got := map[string]any{
		"branch": r.Branch, "target_ref": string(r.TargetRef), "contract_version": r.ContractVersion,
		"goal": r.Contract.Goal, "diff_stat": r.DiffStat, "base_ref": string(r.BaseRef),
		"changed_files": specArray(r.ChangedFiles), "direct_runs": r.HasDirectBranchRuns,
		"trunk_files": specArray(r.TrunkDirectCommitFiles),
		"base_pinned": r.MergeBaseSHA != nil && *r.MergeBaseSHA == r.MainBaseSHA,
	}
	if !reflect.DeepEqual(got, f["cases"].([]any)[0]) || r.InstanceID != branch.InstanceID {
		t.Fatal(got)
	}
	sample := map[string]any{"verdict": "PASS", "intent_aligned": true}
	reviewPortCommit(t, child.ChildWT, "changed\n")
	if _, err = e.CommitBranchReview(repo, r, sample, worktree.CommitBranchReviewOptions{}); err == nil {
		t.Fatal("stale review accepted")
	}
	before, err := e.ActiveBranch(repo, "task")
	stateMust(t, err)
	if len(before.Reviews) != 0 {
		t.Fatal("stale review archived")
	}
}

func TestOCCReviewPortErrors(t *testing.T) {
	e, repo := engineRepo(t)
	missing := filepath.Join(repo, "missing")
	if _, _, err := e.OpenBranchReview(missing, "task"); err == nil {
		t.Fatal("opened missing repo")
	}
	_, _, err := e.OpenBranchReview(repo, "main")
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	if _, err := e.CommitBranchReview(missing, worktree.BranchReviewSnapshot{}, nil, worktree.CommitBranchReviewOptions{}); err == nil {
		t.Fatal("commit to missing repo")
	}
}
