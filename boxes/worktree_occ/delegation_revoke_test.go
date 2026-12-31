package worktree_occ

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCDelegateRevokeContract(t *testing.T) {
	e, repo, s, lease, _ := openDelegationExample(t)
	f, err := ReadJSON("../../tests/fixtures/occdelegaterevoke.json")
	stateMust(t, err)
	_, err = e.ShrinkDelegation(repo, lease.ChildBranch, []string{"src/**"})
	stateMust(t, err)
	first, err := e.AbortDelegation(repo, lease.ChildBranch, "closed", nil)
	stateMust(t, err)
	_, err = e.AbortDelegation(repo, lease.ChildBranch, "again", nil)
	stateRequireCode(t, err, "DELEGATION_REVOKED")
	next, err := e.OpenDelegation(repo, worktree.OpenDelegationOptions{
		Branch: "task", DeputyID: "next", Allow: []string{"src/**", "lib/**"}, Goal: "delegate", Gate: "git status --porcelain", Protect: []string{"private/**"},
	})
	stateMust(t, err)
	second, err := e.EscalateDelegation(repo, next["child_branch"].(string), "return", nil)
	stateMust(t, err)
	for i, result := range []map[string]any{first, second} {
		expected := rowMap(rowMap(f["cases"].([]any)[i])["expected"])
		for key, want := range expected {
			if !reflect.DeepEqual(result[key], want) {
				t.Errorf("%s got %#v want %#v", key, result[key], want)
			}
		}
		stored, err := ReadDelegation(s, result["delegation_id"].(string))
		stateMust(t, err)
		if stored.Generation != 2 || string(stored.State) != expected["state"] {
			t.Fatal(stored)
		}
	}
}

func TestRevokeCandidateErrors(t *testing.T) {
	e, repo := engineRepo(t)
	missing := filepath.Join(repo, "missing")
	if _, err := e.AbortDelegation(missing, "task", "", nil); err == nil {
		t.Fatal("missing repository")
	}
	_, err := e.AbortDelegation(repo, "main", "", nil)
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	_, err = e.AbortDelegation(repo, "task", "", nil)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	blocked := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(blocked.Root, nil, 0600))
	_, _, err = revocationCandidates(blocked, "task")
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = finishRevocation(repo, blocked, "task", "id", worktree.DelegationAborted, "")
	stateRequireCode(t, err, "BAD_STATE_PATH")
	if !childAlreadyGone(vocab.NewError("lease", "LEASE_NOT_FOUND", "id")) || !childAlreadyGone(vocab.NewError("lease", "LEASE_MISMATCH", "id")) || childAlreadyGone(errors.New("unconfirmed")) {
		t.Fatal("wrong cancellation race classification")
	}
}

func TestRevokeCompareAfterAbort(t *testing.T) {
	e, repo, s, lease, _ := openDelegationExample(t)
	target := vocab.HeadsPrefix + lease.ChildBranch
	_, err := finishRevocation(repo, s, target, "missing", worktree.DelegationAborted, "")
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	changed := lease
	changed.Goal = "different"
	_, err = revokeActive(repo, s, target, changed, worktree.DelegationAborted, "")
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	_, err = revokeActive(repo, s, "refs/heads/feat/task--dep-other", lease, worktree.DelegationAborted, "")
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	if _, err = revokeActive(filepath.Join(repo, "missing"), s, target, lease, worktree.DelegationEscalated, ""); err == nil {
		t.Fatal("escalated without a checkout")
	}
	dir, err := s.Subdir(vocab.DelegationsSubdir, false)
	stateMust(t, err)
	stateMust(t, os.Chmod(dir, 0500))
	_, err = revokeActive(repo, s, target, lease, worktree.DelegationAborted, "")
	stateMust(t, os.Chmod(dir, 0700))
	if err == nil {
		t.Fatal("failed revocation reported success")
	}
	lease.State = worktree.DelegationAbsorbed
	stateMust(t, SaveDelegation(s, lease))
	done, err := e.AbortDelegation(repo, lease.ChildBranch, "ignore", nil)
	stateMust(t, err)
	replay, err := finishRevocation(repo, s, target, lease.DelegationID, worktree.DelegationAborted, "")
	stateMust(t, err)
	if !reflect.DeepEqual(done, replay) || done["state"] != "ABSORBED" {
		t.Fatal(done, replay)
	}
}

func TestRevokeOutstandingChild(t *testing.T) {
	e, repo, s, lease, _ := openDelegationExample(t)
	target := vocab.HeadsPrefix + lease.ChildBranch
	item := map[string]any{"slice_id": "s", "generation": 1, "spec": map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}}}}
	run := map[string]any{"run_id": "r", "instance_id": lease.ChildInstanceID, "target_ref": target, "slices": map[string]any{"s": item}}
	row := NewLease(run, item, "request", "attempt", nil)
	row["state"] = "UNKNOWN"
	stateMust(t, s.SaveRun(run))
	result, err := revokeActive(repo, s, target, lease, worktree.DelegationAborted, "")
	stateMust(t, err)
	if result["ok"] != false || result["code"] != "OPEN_CHILD_LEASES" || len(result["open_child_leases"].([]any)) != 1 {
		t.Fatal(result)
	}
	_, err = revokeActive(repo, s, target, lease, worktree.DelegationEscalated, "")
	stateRequireCode(t, err, "OPEN_CHILD_LEASES")
	if got, err := e.AbortDelegation(repo, lease.ChildBranch, "stop", nil); err == nil && got["ok"] == true {
		t.Fatal("revoked through unknown worker")
	}
	row["generation"] = "bad"
	stateMust(t, s.SaveRun(run))
	if _, err = revokeActive(repo, s, target, lease, worktree.DelegationAborted, ""); err == nil {
		t.Fatal("bad lease ignored")
	}
	_, err = outstandingChildren(target, lease, []worktree.ScopeLease{{CreatedTS: math.NaN()}}, worktree.DelegationAborted)
	if err == nil {
		t.Fatal("invalid child time")
	}
	lease.CreatedTS = math.NaN()
	if _, err = outstandingChildren(target, lease, nil, worktree.DelegationEscalated); err == nil {
		t.Fatal("invalid delegation time")
	}
}

func TestFreezeDraft(t *testing.T) {
	e, repo, s, lease, wt := openDelegationExample(t)
	target := vocab.HeadsPrefix + lease.ChildBranch
	missing := filepath.Join(repo, "missing")
	if _, _, err := freezeDraft(missing, s, target, lease); err == nil {
		t.Fatal("missing repo")
	}
	_, _, err := freezeDraft(repo, s, "refs/heads/feat/task--dep-absent", lease)
	stateRequireCode(t, err, "CHILD_WORKTREE_REQUIRED")
	if _, _, err = pinDraft(repo, missing, target, lease); err == nil {
		t.Fatal("missing checkout")
	}
	if _, _, err = pinDraft(repo, filepath.Join(repo, ".git"), target, lease); err == nil {
		t.Fatal("bare checkout accepted")
	}
	reviewPortCommit(t, wt, "draft\n")
	tip, err := Head(wt)
	stateMust(t, err)
	if _, _, err = pinDraft(missing, wt, target, lease); err == nil {
		t.Fatal("missing draft repository")
	}
	bad := lease
	bad.DelegationID = "another"
	_, err = Git(repo, "update-ref", DraftRef(bad)+"/child", tip)
	stateMust(t, err)
	if _, _, err = pinDraft(repo, wt, target, bad); err == nil {
		t.Fatal("draft write error lost")
	}
	_, err = Git(repo, "update-ref", DraftRef(lease), lease.BaseSHA)
	stateMust(t, err)
	_, _, err = pinDraft(repo, wt, target, lease)
	stateRequireCode(t, err, "DRAFT_MISMATCH")
	_, err = Git(repo, "update-ref", "-d", DraftRef(lease))
	stateMust(t, err)
	first, _, err := pinDraft(repo, wt, target, lease)
	stateMust(t, err)
	if first == nil || *first != tip {
		t.Fatal("draft missing")
	}
	stateMust(t, os.WriteFile(filepath.Join(wt, "local.txt"), []byte("dirty"), 0600))
	view, err := e.EscalateDelegation(repo, lease.ChildBranch, "freeze", nil)
	stateMust(t, err)
	if view["frozen_draft_sha"] != tip || !reflect.DeepEqual(view["dirty_paths"], []any{"local.txt"}) {
		t.Fatal(view)
	}
}

func TestCancelUnpublished(t *testing.T) {
	_, repo, s, lease, _ := openDelegationExample(t)
	target := vocab.HeadsPrefix + lease.ChildBranch
	broken := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(broken.Root, nil, 0600))
	stateRequireCode(t, cancelUnpublished(repo, broken, lease), "BAD_STATE_PATH")
	dir, err := s.Subdir(vocab.MergesSubdir, true)
	stateMust(t, err)
	stateMust(t, os.Chmod(dir, 0))
	err = cancelUnpublished(repo, s, lease)
	stateMust(t, os.Chmod(dir, 0700))
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	pending := filepath.Join(dir, "."+lease.BaseSHA+".pending")
	stateMust(t, os.WriteFile(pending, []byte("bad"), 0600))
	stateRequireCode(t, cancelUnpublished(repo, s, lease), "BAD_STATE_RECORD")
	_, err = revokeActive(repo, s, target, lease, worktree.DelegationAborted, "")
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	record := map[string]any{"delegation_id": "other", "dest_ref": vocab.MainRef, "main_before": lease.BaseSHA, "main_after": lease.BaseSHA, "verified_sha": lease.BaseSHA}
	stateMust(t, WriteJSON(pending, record))
	stateMust(t, cancelUnpublished(repo, s, lease))
	if _, err = os.Stat(pending); err != nil {
		t.Fatal("discarded unrelated journal")
	}
	record["delegation_id"] = lease.DelegationID
	stateMust(t, WriteJSON(pending, record))
	if err = cancelUnpublished(filepath.Join(repo, "missing"), s, lease); err == nil {
		t.Fatal("missing repo")
	}
	stateMust(t, cancelUnpublished(repo, s, lease))
	if _, err = os.Stat(pending); !os.IsNotExist(err) {
		t.Fatal("journal retained", err)
	}
	record["dest_ref"] = "refs/heads/feat/setup"
	if err = cancelPending(repo, pending, record); err == nil {
		t.Fatal("unregistered checkout")
	}
	record["dest_ref"] = vocab.MainRef
	stateMust(t, os.WriteFile(filepath.Join(repo, "dirty"), []byte("unsafe"), 0600))
	if err = cancelPending(repo, pending, record); err == nil {
		t.Fatal("dirty checkout restored")
	}
}
