package worktree_occ

import (
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func engineRepo(t *testing.T) (*WorktreeOccEngine, string) {
	t.Helper()
	repo := t.TempDir()
	statusRepository(t, repo, "refs/heads/feat/setup")
	engine := &WorktreeOccEngine{ConfigDir: t.TempDir()}
	return engine, repo
}

func TestOCCEngineContract(t *testing.T) {
	e, repo := engineRepo(t)
	f, err := ReadJSON("../../tests/fixtures/occengine.json")
	stateMust(t, err)
	for _, raw := range f["cases"].([]any) {
		row := rowMap(raw)
		branch := row["branch"].(string)
		history := row["history"].(bool)
		got, err := e.Status(repo, worktree.StatusOptions{Branch: &branch, IncludeHistory: &history})
		stateMust(t, err)
		matches, err := e.RunMatchesBranch(repo, "unknown", branch, nil, nil)
		stateMust(t, err)
		if matches != row["matches"] || !reflect.DeepEqual(got, row["expected"]) {
			t.Fatal(got, matches, row)
		}
	}
	contract := snapshot.DefaultBranchContract()
	stateMust(t, e.CheckBudget(contract, nil, nil, vocab.IntegerOf(1)))
	child, err := e.ResolveChildWorktree(repo, "task")
	if err != nil || child == nil || child.Registered {
		t.Fatal(child, err)
	}
	contract.Goal = "deliver"
	configured, err := e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	active, err := e.ActiveBranch(repo, "task")
	stateMust(t, err)
	if active.Contract.Goal != "deliver" || active.InstanceID == "" || active.InstanceID != configured.InstanceID {
		t.Fatal(active, configured)
	}
}

func TestOCCEngineErrors(t *testing.T) {
	e, repo := engineRepo(t)
	missing := filepath.Join(repo, "missing")
	contract := snapshot.DefaultBranchContract()
	if _, err := e.BranchConfigure(missing, "task", contract, worktree.BranchConfigureOptions{}); err == nil {
		t.Fatal("missing repo")
	}
	if _, err := e.ActiveBranch(missing, "task"); err == nil {
		t.Fatal("missing repo")
	}
	_, err := e.BranchConfigure(repo, "main", contract, worktree.BranchConfigureOptions{})
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	_, err = e.ActiveBranch(repo, "main")
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	if _, err = e.Status(missing, worktree.StatusOptions{}); err == nil {
		t.Fatal("missing repo")
	}
	id := "gone"
	_, err = e.Status(repo, worktree.StatusOptions{SliceID: &id})
	stateRequireCode(t, err, "RUN_REQUIRED")
	_, err = e.Status(repo, worktree.StatusOptions{RunID: &id})
	stateRequireCode(t, err, "RUN_NOT_FOUND")
	if result, err := e.ResolveChildWorktree(missing, "task"); err != nil || result != nil {
		t.Fatal(result, err)
	}
	if matched, err := e.RunMatchesBranch(missing, "run", "task", nil, nil); err != nil || matched {
		t.Fatal(matched, err)
	}
}
