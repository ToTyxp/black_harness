package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func bindingData(t *testing.T) (map[string]any, *State) {
	t.Helper()
	data, err := ReadJSON("../../tests/fixtures/occbinding.json")
	stateMust(t, err)
	s := NewState(t.TempDir(), t.TempDir())
	instance := rowMap(data["instance"])
	path, err := InstancePath(s, instance["target_ref"].(string), true)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, instance))
	stateMust(t, s.SaveRun(rowMap(data["run"])))
	return data, s
}

func TestOCCBindingContract(t *testing.T) {
	data, s := bindingData(t)
	repo := t.TempDir()
	statusRepository(t, repo, "refs/heads/feat/other")
	status := resolveChildWorktree(repo, s, "task")
	if status == nil {
		t.Fatal("no branch worktree")
	}
	status.ChildWT = filepath.Base(status.ChildWT)
	got, err := RecordMap(status)
	stateMust(t, err)
	if !reflect.DeepEqual(got, data["status"]) {
		t.Fatalf("got %#v want %#v", got, data["status"])
	}
	for _, raw := range data["cases"].([]any) {
		row := rowMap(raw)
		protect, _ := specStrings(row["protect"])
		if got := runMatchesBranch(s, "binding", row["branch"].(string), protect, nil); got != row["matches"] {
			t.Fatalf("got %v want %v", got, row)
		}
	}
}

func TestOCCBindingFailures(t *testing.T) {
	data, s := bindingData(t)
	run := rowMap(data["run"])
	item := rowMap(rowMap(run["slices"])["s"])
	required := []string{"docs/**"}
	item["staged_oid"] = nil
	stateMust(t, s.SaveRun(run))
	if !runMatchesBranch(s, "binding", "task", required, nil) || runMatchesBranch(s, "binding", "task", []string{"other"}, nil) {
		t.Fatal("branch protection mismatch")
	}
	if runMatchesBranch(s, "..", "task", nil, nil) || runMatchesBranch(s, "missing", "task", nil, nil) || runMatchesBranch(s, "binding", "task", []string{"../bad"}, nil) {
		t.Fatal("invalid binding granted")
	}
	patch := &worktree.SlicePatch{SliceID: "s", Patch: map[string]any{"intent": "new"}}
	if !runMatchesBranch(s, "binding", "task", required, patch) {
		t.Fatal("safe patch denied")
	}
	patch.Patch["unknown"] = true
	if runMatchesBranch(s, "binding", "task", required, patch) {
		t.Fatal("bad patch granted")
	}
	delete(patch.Patch, "unknown")
	item["ready"] = false
	stateMust(t, s.SaveRun(run))
	if runMatchesBranch(s, "binding", "task", required, patch) {
		t.Fatal("unready patch granted")
	}
	item["reservation"] = map[string]any{}
	item["staged_oid"] = "a"
	stateMust(t, s.SaveRun(run))
	if !runMatchesBranch(s, "binding", "task", required, patch) || runMatchesBranch(s, "binding", "task", required, nil) {
		t.Fatal("staged protections ignored")
	}
	run["slices"] = map[string]any{}
	stateMust(t, s.SaveRun(run))
	if runMatchesBranch(s, "binding", "task", required, nil) {
		t.Fatal("empty run granted")
	}
	run["delegation_generation"] = 1
	stateMust(t, s.SaveRun(run))
	if runMatchesBranch(s, "binding", "task", nil, nil) {
		t.Fatal("invalid generation granted")
	}
}

func TestChildWorktreeLookup(t *testing.T) {
	_, s := bindingData(t)
	repo := t.TempDir()
	statusRepository(t, repo, "refs/heads/feat/other")
	stateMust(t, os.MkdirAll(ChildPath(s, "refs/heads/feat/task"), 0700))
	if resolveChildWorktree(repo, s, "main") != nil || resolveChildWorktree(filepath.Join(repo, "missing"), s, "task") != nil {
		t.Fatal("invalid repository or child accepted")
	}
	if got := resolveChildWorktree(repo, s, "missing"); got == nil || got.Registered {
		t.Fatal(got)
	}
	stateMust(t, os.WriteFile(filepath.Join(s.Root, vocab.RunLocksSubdir, "bad.json"), []byte("bad"), 0600))
	if resolveChildWorktree(repo, s, "task") != nil {
		t.Fatal("bad leases ignored")
	}
	stateMust(t, os.WriteFile(filepath.Join(s.Root, vocab.DelegationsSubdir), nil, 0600))
	if resolveChildWorktree(repo, s, "task") != nil {
		t.Fatal("bad delegation path ignored")
	}
	path, err := InstancePath(s, "refs/heads/feat/task", false)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, map[string]any{}))
	if resolveChildWorktree(repo, s, "task") != nil {
		t.Fatal("bad branch accepted")
	}
	f := recordExample(t)
	row, err := ReadInstance(f.state, f.record, true)
	stateMust(t, err)
	branch := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(f.target), f.instance["instance_id"].(string))
	branch.Contract = row.Contract
	status := guard.NewBranchWorktreeStatus("child", true)
	if !applyDelegationStatus(&status, f.state, branch) || status.DelegationID != f.id || status.DelegationState != "ACTIVE" || status.DelegationParentRef != f.parent {
		t.Fatal(status)
	}
	branch.Contract.DelegationDepth++
	if branchBinding(repo, f.state, f.target, &branch) != nil {
		t.Fatal("invalid branch projected")
	}
	if applyDelegationStatus(&status, f.state, branch) {
		t.Fatal("mismatched lease accepted")
	}
}
