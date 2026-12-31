package worktree_occ

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func managedChildRepo(t *testing.T) (string, *State, string) {
	t.Helper()
	repo := gitTestRepo(t)
	tip := gitTestCommit(t, repo, "file", "base")
	return repo, NewState(filepath.Join(repo, ".git"), filepath.Join(runtimeenv.ResolveCanonicalPath(t.TempDir()), "workspace")), tip
}

func TestOCCChildContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Target, Path, Short, Coordinator string
			Reused                           bool
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_child.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing original child case")
	}
	for _, tc := range f.Cases {
		repo, s, base := managedChildRepo(t)
		contract := snapshot.DefaultBranchContract()
		path, short, tip, b, err := Child(repo, s, tc.Target, contract, tc.Coordinator)
		if err != nil || path != filepath.Join(filepath.Dir(s.WorkspaceRoot), tc.Path) || tip != base || short != tc.Short || b.Coordinator != tc.Coordinator {
			t.Fatalf("child %s %s %s %+v %v", path, short, tip, b, err)
		}
		_, _, _, other, err := Child(repo, s, tc.Target, contract, "")
		if err != nil || (other.InstanceID == b.InstanceID) != tc.Reused {
			t.Fatalf("reuse %+v %v", other, err)
		}
		gitTestLine(t, repo, "worktree", "lock", path)
		if err := CleanupChild(repo, s, tc.Target, tip); err == nil {
			t.Fatal("locked checkout removed")
		}
		gitTestLine(t, repo, "worktree", "unlock", path)
		gitTestWrite(t, path, "scratch", "work")
		if err := CleanupChild(repo, s, tc.Target, tip); err == nil {
			t.Fatal("dirty checkout removed")
		}
		if err := os.Remove(filepath.Join(path, "scratch")); err != nil {
			t.Fatal(err)
		}
		if err := CleanupChild(repo, s, tc.Target, tip); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatal("checkout retained")
		}
		if err := DeleteBranchSnapshot(s, tc.Target); err != nil {
			t.Fatal(err)
		}
		if oid, err := RefOID(repo, tc.Target); err != nil || oid != "" {
			t.Fatalf("ref not cleared: %s %v", oid, err)
		}
	}
}

func TestChildRebuild(t *testing.T) {
	repo, s, base := managedChildRepo(t)
	contract := snapshot.DefaultBranchContract()
	target := "refs/heads/feat/topic"
	path, _, _, first, err := Child(repo, s, target, contract, "")
	if err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "worktree", "remove", path)
	gitTestLine(t, repo, "branch", "-D", "feat/topic")
	invalid := contract
	bad := math.NaN()
	invalid.DeadlineTS = &bad
	if _, _, _, _, err := Child(repo, s, target, invalid, ""); err == nil {
		t.Fatal("expected save failure")
	}
	if oid, err := RefOID(repo, target); err != nil || oid != "" {
		t.Fatalf("rebuild published %s %v", oid, err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("leaked checkout: %v", err)
	}
	if _, err := addChild(repo, path, target, vocab.MainRef, "", true); err != nil {
		t.Fatal(err)
	}
	if err := rollbackRebuild(repo, s, target, base, first.InstanceID); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("detached checkout retained")
	}
	_, _, _, next, err := Child(repo, s, target, contract, "")
	if err != nil || next.InstanceID == first.InstanceID {
		t.Fatalf("rebuild %+v %v", next, err)
	}
	if err := rollbackRebuild(repo, s, target, base, first.InstanceID); err != nil {
		t.Fatal(err)
	}
	if got, err := RegisteredChild(repo, s, target); err != nil || got != path {
		t.Fatal("rollback removed new instance")
	}
}

func TestChildFailures(t *testing.T) {
	repo, s, base := managedChildRepo(t)
	contract := snapshot.DefaultBranchContract()
	target := "refs/heads/feat/topic"
	missing := filepath.Join(repo, "missing")
	if _, _, _, _, err := Child(missing, s, target, contract, ""); err == nil {
		t.Fatal("bad repo")
	}
	if _, _, _, err := PrepareChildWorktree(missing, s, target, vocab.MainRef, false); err == nil {
		t.Fatal("bad ref lookup")
	}
	if _, _, _, err := prepareCheckout(missing, s, target, vocab.MainRef, "", false, false); err == nil {
		t.Fatal("bad worktrees")
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, vocab.MainRef, vocab.MainRef, true); err == nil {
		t.Fatal("duplicate delegation")
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, target+"--dep-ui", vocab.MainRef, false); err == nil {
		t.Fatal("inactive delegation")
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, vocab.MainRef, vocab.MainRef, false); err == nil {
		t.Fatal("occupied branch")
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, target, "missing", false); err == nil {
		t.Fatal("bad base")
	}
	if _, err := detachedTip(repo, missing); err == nil {
		t.Fatal("missing checkout")
	}
	if _, err := CleanChildCheckout(missing, s, target, base); err == nil {
		t.Fatal("bad repo")
	}
	if path, err := CleanChildCheckout(repo, s, target, base); err != nil || path != "" {
		t.Fatalf("unexpected checkout %q %v", path, err)
	}
	gitTestLine(t, repo, "branch", "feat/topic", base)
	child, _, _, err := PrepareChildWorktree(repo, s, target, vocab.MainRef, false)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := prepareCheckout(repo, s, target, vocab.MainRef, "", false, false); err == nil {
		t.Fatal("unregistered ref")
	}
	gitTestLine(t, repo, "worktree", "remove", child)
	if err := os.Mkdir(child, 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, target, vocab.MainRef, false); err == nil {
		t.Fatal("path occupied")
	}
	if _, _, _, err := PrepareChildWorktree(repo, s, target+"--dep-ui", vocab.MainRef, true); err != nil {
		t.Fatal(err)
	}
	other := NewState(s.Common, filepath.Join(repo, "file"))
	if _, _, _, err := PrepareChildWorktree(repo, other, target, vocab.MainRef, false); err == nil {
		t.Fatal("file as workspace")
	}
	corrupt := NewState(filepath.Join(repo, "file"), s.WorkspaceRoot)
	if _, _, _, _, err := Child(repo, corrupt, target, contract, ""); err == nil {
		t.Fatal("invalid state")
	}
	if err := DeleteBranchSnapshot(corrupt, target); err == nil {
		t.Fatal("invalid state")
	}
	if _, _, _, err := prepareCheckout(repo, corrupt, target+"-other", vocab.MainRef, "", false, false); err == nil {
		t.Fatal("lease lookup failure")
	}
	path, err := InstancePath(s, target, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	gitTestWrite(t, path, "data", "occupied")
	if err := DeleteBranchSnapshot(s, target); err == nil {
		t.Fatal("deleted nonempty record directory")
	}
}

func TestChildRollbackOwner(t *testing.T) {
	repo, s, base := managedChildRepo(t)
	target := "refs/heads/feat/x"
	contract := snapshot.DefaultBranchContract()
	contract.BaseRef = "not-found"
	if _, _, _, _, err := Child(repo, s, target, contract, ""); err == nil {
		t.Fatal("missing base")
	}
	contract.BaseRef = vocab.MainRef
	child, _, _, b, err := Child(repo, s, target, contract, "")
	if err != nil {
		t.Fatal(err)
	}
	bad := repo + "/does-not-exist"
	if err := rollbackRebuild(bad, s, target, base, b.InstanceID); err == nil {
		t.Fatal("missing repository (registered)")
	}
	if err := os.Chmod(filepath.Dir(child), 0500); err != nil {
		t.Fatal(err)
	}
	err = removeChildCheckout(repo, s, target, base)
	if reset := os.Chmod(filepath.Dir(child), 0700); reset != nil {
		t.Fatal(reset)
	}
	if err == nil {
		t.Fatal("ignored worktree removal error")
	}
}

func TestChildRollbackDetached(t *testing.T) {
	repo, s, base := managedChildRepo(t)
	target := "refs/heads/feat/x"
	child, _, _, b, err := Child(repo, s, target, snapshot.DefaultBranchContract(), "")
	if err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "worktree", "remove", child)
	if err := rollbackRebuild(repo+"/missing", s, target, base, b.InstanceID); err == nil {
		t.Fatal("missing repository (unregistered)")
	}
	if err := rollbackRebuild(repo, s, target, base, b.InstanceID); err != nil {
		t.Fatal(err)
	}
	if got, err := RefOID(repo, target); err != nil || got != "" {
		t.Fatal("old tip retained")
	}
	gitTestLine(t, repo, "worktree", "add", "--quiet", "--detach", "--", child, base)
	gitTestWrite(t, child, "new", "untracked")
	if err := rollbackRebuild(repo, s, target, base, b.InstanceID); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(child, "new")); err != nil {
		t.Fatal("dirty checkout removed")
	}
	if err := os.Chmod(child, 0000); err != nil {
		t.Fatal(err)
	}
	err = rollbackRebuild(repo, s, target, base, b.InstanceID)
	if reset := os.Chmod(child, 0700); reset != nil {
		t.Fatal(reset)
	}
	if err == nil {
		t.Fatal("ignored inaccessible checkout")
	}
	gitTestLine(t, repo, "worktree", "lock", child)
	if err := rollbackRebuild(repo, s, target, base, b.InstanceID); err == nil {
		t.Fatal("locked removal error ignored")
	}
}

func TestChildRequiresDelegatedRef(t *testing.T) {
	repo, s, _ := managedChildRepo(t)
	records, err := ReadJSON("../../tests/fixtures/occrecords.json")
	if err != nil {
		t.Fatal(err)
	}
	lease := records["lease"].(map[string]any)
	instance := records["instance"].(map[string]any)
	key := lease["delegation_id"].(string)
	target := instance["target_ref"].(string)
	dp, err := DelegationPath(s, key, true)
	if err != nil {
		t.Fatal(err)
	}
	ip, err := InstancePath(s, target, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := WriteJSON(dp, lease); err != nil {
		t.Fatal(err)
	}
	if err := WriteJSON(ip, instance); err != nil {
		t.Fatal(err)
	}
	_, _, _, err = PrepareChildWorktree(repo, s, target, vocab.MainRef, false)
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != "TARGET_BRANCH_MISSING" {
		t.Fatalf("unbound Git ref: %#v", err)
	}
}
