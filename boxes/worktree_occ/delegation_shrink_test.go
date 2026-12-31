package worktree_occ

import (
	"math"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func openDelegationExample(t *testing.T) (*WorktreeOccEngine, string, *State, worktree.DelegationLease, string) {
	t.Helper()
	e, repo, state, _, opts := delegationParent(t)
	opened, err := e.OpenDelegation(repo, opts)
	stateMust(t, err)
	lease, err := ReadDelegation(state, opened["delegation_id"].(string))
	stateMust(t, err)
	return e, repo, state, lease, opened["child_wt"].(string)
}

func TestOCCDelegateShrinkContract(t *testing.T) {
	e, repo, s, lease, wt := openDelegationExample(t)
	f, err := ReadJSON("../../tests/fixtures/occdelegateshrink.json")
	stateMust(t, err)
	want := rowMap(rowMap(f["cases"].([]any)[0])["expected"])
	next := []string{"src/**"}
	stale := filepath.Join(wt, "out")
	stateMust(t, os.WriteFile(stale, []byte("out"), 0600))
	_, err = e.ShrinkDelegation(repo, lease.ChildBranch, next)
	stateRequireCode(t, err, "SCOPE_SHRINK_DENIED")
	original, err := ReadDelegation(s, lease.DelegationID)
	stateMust(t, err)
	if !reflect.DeepEqual(lease, original) {
		t.Fatal("failed shrink mutated the lease")
	}
	stateMust(t, os.Remove(stale))
	result, err := e.ShrinkDelegation(repo, lease.ChildBranch, next)
	stateMust(t, err)
	for key, v := range want {
		if !reflect.DeepEqual(result[key], v) {
			t.Fatalf("field %s=%#v want %#v", key, result[key], v)
		}
	}
	stored, err := ReadDelegation(s, lease.DelegationID)
	stateMust(t, err)
	if !reflect.DeepEqual(stored.WriteScope, next) || stored.Generation != lease.Generation || stored.UpdatedTS < lease.UpdatedTS {
		t.Fatal(stored)
	}
	_, err = e.ShrinkDelegation(repo, lease.ChildBranch, next)
	stateRequireCode(t, err, "SCOPE_SHRINK_DENIED")
}

func TestOCCShrinkRefusals(t *testing.T) {
	e, repo, s, lease, _ := openDelegationExample(t)
	target := vocab.HeadsPrefix + lease.ChildBranch
	missing := filepath.Join(repo, "missing")
	for _, tc := range []struct{ root, branch, pattern string }{
		{missing, lease.ChildBranch, "src/**"}, {repo, "main", "src/**"}, {repo, "absent", "src/**"},
		{repo, "task", "src/**"}, {repo, lease.ChildBranch, "../escape"}, {repo, lease.ChildBranch, "[abc]"},
	} {
		if _, err := e.ShrinkDelegation(tc.root, tc.branch, []string{tc.pattern}); err == nil {
			t.Fatal(tc)
		}
	}
	proposed := []string{"src/**"}
	_, err := shrinkCandidate(s, "refs/heads/feat/missing--dep-x", proposed)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	_, err = shrinkCandidate(s, target, []string{"../escape"})
	stateRequireCode(t, err, "SCOPE_SHRINK_DENIED")
	if _, err = narrowDelegation(missing, s, target, proposed, lease); err == nil {
		t.Fatal("missing ref")
	}
	if _, err = narrowDelegation(repo, NewState(t.TempDir(), t.TempDir()), target, proposed, lease); err == nil {
		t.Fatal("missing worktree")
	}
	if _, err = commitNarrowing(missing, s, target, lease.BaseSHA, lease); err == nil {
		t.Fatal("missing repo")
	}
	_, err = commitNarrowing(repo, s, target, "drift", lease)
	stateRequireCode(t, err, "BRANCH_CAS_FAILED")
	bad := lease
	bad.CreatedTS = math.NaN()
	if _, err = commitNarrowing(repo, s, target, lease.BaseSHA, bad); err == nil {
		t.Fatal("failed write ignored")
	}
	if _, err = delegationResponse(bad); err == nil {
		t.Fatal("invalid lease projected")
	}
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	stateMust(t, os.WriteFile(filepath.Join(dir, "bad.json"), []byte("broken"), 0600))
	_, err = shrinkCandidate(s, target, proposed)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestOCCShrinkLockFailure(t *testing.T) {
	e, repo := engineRepo(t)
	_, s, err := e.repository(repo)
	stateMust(t, err)
	stateMust(t, os.MkdirAll(filepath.Join(s.Root, vocab.PolicyLockFile), 0700))
	if _, err = e.ShrinkDelegation(repo, "task", []string{"src/**"}); err == nil {
		t.Fatal("unavailable lock ignored")
	}
}
