package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestOCCMergePortContract(t *testing.T) {
	data, err := ReadJSON("../../tests/fixtures/occmergeport.json")
	stateMust(t, err)
	e, repo := engineRepo(t)
	parentContract := snapshot.DefaultBranchContract()
	parentContract.Goal = "review"
	parent, err := e.BranchConfigure(repo, "task", parentContract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	task, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || task == nil || !task.Registered {
		t.Fatal(task, err)
	}
	reviewPortCommit(t, task.ChildWT, "review\n")
	base, err := Head(task.ChildWT)
	stateMust(t, err)
	childContract := snapshot.DefaultBranchContract()
	childContract.Goal, childContract.BaseRef = "unit", string(parent.TargetRef)
	specified := true
	opts := worktree.BranchConfigureOptions{BaseSpecified: &specified}
	child, err := e.BranchConfigure(repo, "part", childContract, opts)
	stateMust(t, err)
	part, err := e.ResolveChildWorktree(repo, "part")
	if err != nil || part == nil || !part.Registered {
		t.Fatal(part, err)
	}
	reviewPortCommit(t, part.ChildWT, "part\n")
	head, err := Head(part.ChildWT)
	stateMust(t, err)
	if delivery, err := e.VerifiedDelivery(repo, child, head); err != nil || delivery != nil {
		t.Fatal(delivery, err)
	}
	_, err = e.MergeBranch(repo, "part", head, false)
	stateRequireCode(t, err, "CHILD_GATE_FAILED")
	childContract.Gate = "git status --porcelain"
	child, err = e.BranchConfigure(repo, "part", childContract, opts)
	stateMust(t, err)
	raw, err := json.Marshal(data["cases"].([]any)[0])
	stateMust(t, err)
	want := strings.NewReplacer("$BASE", base, "$HEAD", head, "$CHILD", child.InstanceID, "$PARENT", parent.InstanceID).Replace(string(raw))
	for range 2 {
		receipt, err := e.MergeBranch(repo, "part", head, false)
		stateMust(t, err)
		if _, err := os.Stat(receipt.MergeRecord); err != nil {
			t.Fatal(err)
		}
		selected := map[string]any{
			"target_ref": receipt.TargetRef, "dest_ref": receipt.DestRef, "main_before": receipt.MainBefore, "main_after": receipt.MainAfter,
			"verified_sha": receipt.VerifiedSHA, "run_ids": receipt.RunIDs, "slice_dispositions": receipt.SliceDispositions,
			"merged_child": receipt.MergedChild, "parent_instance_id": receipt.ParentInstanceID,
		}
		fields, err := RecordMap(selected)
		stateMust(t, err)
		got, err := json.Marshal(fields)
		stateMust(t, err)
		if string(got) != want {
			t.Fatalf("merge %s want %s", got, want)
		}
	}
	actual, err := Head(task.ChildWT)
	stateMust(t, err)
	if actual != head {
		t.Fatal("parent checkout not advanced")
	}
}

func TestOCCMergePortRefusals(t *testing.T) {
	e, repo := engineRepo(t)
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "review"
	_, err := e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	task, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || task == nil || !task.Registered {
		t.Fatal(task, err)
	}
	reviewPortCommit(t, task.ChildWT, "review\n")
	head, err := Head(task.ChildWT)
	stateMust(t, err)
	_, err = e.MergeBranch(repo, "task", head, false)
	stateRequireCode(t, err, "NOT_A_SUBBRANCH")
	_, err = e.TakeoverDelegation(repo, "task", head)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	_, err = e.MergeMain(repo, "task", head, false, nil)
	stateRequireCode(t, err, "DELIVERY_REVIEW_REQUIRED")
	missing := filepath.Join(repo, "missing")
	if _, err = e.MergeMain(missing, "task", head, false, nil); err == nil {
		t.Fatal("missing main")
	}
	if _, err = e.MergeBranch(missing, "part", head, false); err == nil {
		t.Fatal("missing branch")
	}
	if _, err = e.TakeoverDelegation(missing, "part", head); err == nil {
		t.Fatal("missing takeover")
	}
}
