package worktree_occ

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func delegationParent(t *testing.T) (*WorktreeOccEngine, string, *State, worktree.BranchInstanceSnapshot, worktree.OpenDelegationOptions) {
	t.Helper()
	e, repo := engineRepo(t)
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "parent"
	contract.Protect = []string{"docs/**"}
	parent, err := e.BranchConfigure(repo, "task", contract, worktree.BranchConfigureOptions{})
	stateMust(t, err)
	_, state, err := e.repository(repo)
	stateMust(t, err)
	opts := worktree.OpenDelegationOptions{Branch: "task", DeputyID: "aux", Allow: []string{"src/**", "lib/**"}, Goal: "delegate", Gate: "git status --porcelain", Protect: []string{"private/**"}}
	return e, repo, state, parent, opts
}

func TestOCCDelegateOpenContract(t *testing.T) {
	e, repo, state, parent, opts := delegationParent(t)
	receipt, err := e.OpenDelegation(repo, opts)
	stateMust(t, err)
	if receipt["created_ts"] != receipt["updated_ts"] || receipt["created_ts"].(float64) <= 0 {
		t.Fatal(receipt)
	}
	delete(receipt, "created_ts")
	delete(receipt, "updated_ts")
	child := receipt["child_instance_id"].(string)
	if !strings.HasPrefix(child, childInstancePrefix) {
		t.Fatal(child)
	}
	tip, err := Head(repo)
	stateMust(t, err)
	data, err := ReadJSON("../../tests/fixtures/occdelegateopen.json")
	stateMust(t, err)
	want := rowMap(data["cases"].([]any)[0])
	raw, err := json.Marshal(rowMap(want["receipt"]))
	stateMust(t, err)
	expected := strings.NewReplacer("$ID", DelegationID(child), "$PARENT", parent.InstanceID, "$CHILD", child, "$REPO", repo, "$WORKSPACE", state.WorkspaceRoot, "$BASE", tip).Replace(string(raw))
	got, err := json.Marshal(receipt)
	stateMust(t, err)
	if string(got) != expected {
		t.Fatalf("got %s want %s", got, expected)
	}
	_, err = e.OpenDelegation(repo, opts)
	stateRequireCode(t, err, "DELEGATION_EXISTS")
	opts.DeputyID = "other"
	if _, err = e.OpenDelegation(repo, opts); err == nil {
		t.Fatal("overlapping scope accepted")
	}
	tipNow, err := RefOID(repo, string(parent.TargetRef))
	stateMust(t, err)
	if tipNow != tip {
		t.Fatal("parent advanced during delegation")
	}
}

func TestOpenDelegationChecks(t *testing.T) {
	e, repo, state, parent, opts := delegationParent(t)
	if _, err := e.OpenDelegation(filepath.Join(repo, "missing"), opts); err == nil {
		t.Fatal("missing repository")
	}
	for _, change := range []func(*worktree.OpenDelegationOptions){
		func(o *worktree.OpenDelegationOptions) { o.Branch = "main" },
		func(o *worktree.OpenDelegationOptions) { o.Branch = "absent" },
		func(o *worktree.OpenDelegationOptions) { o.DeputyID = "!" },
		func(o *worktree.OpenDelegationOptions) { o.Allow = nil },
		func(o *worktree.OpenDelegationOptions) { o.Protect = []string{"a,b"} },
		func(o *worktree.OpenDelegationOptions) { o.Protect = []string{"../x"} },
		func(o *worktree.OpenDelegationOptions) { o.Protect = []string{"a'\"b"} },
		func(o *worktree.OpenDelegationOptions) { o.ReadPins = []string{"../bad"} },
		func(o *worktree.OpenDelegationOptions) { zero := vocab.IntegerOf(0); o.MaxAttempts = &zero },
	} {
		v := opts
		change(&v)
		if _, err := e.OpenDelegation(repo, v); err == nil {
			t.Fatalf("accepted %+v", v)
		}
	}
	child := string(parent.TargetRef) + "--dep-aux"
	path, err := InstancePath(state, child, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, map[string]any{}))
	if _, err = pendingDeputy(repo, state, child); err == nil {
		t.Fatal("broken snapshot")
	}
	stateMust(t, os.Remove(path))
	pending := strings.TrimSuffix(path, ".json") + ".pending"
	stateMust(t, os.WriteFile(pending, []byte("bad"), 0600))
	if _, err = pendingDeputy(repo, state, child); err == nil {
		t.Fatal("invalid pending ignored")
	}
	stateMust(t, os.Remove(pending))
	badRepo := filepath.Join(repo, "missing")
	if _, err = pendingDeputy(badRepo, state, child); err == nil {
		t.Fatal("missing Git")
	}
	_, _, err = prepareDelegation(badRepo, state, parent, child, opts.Allow, nil, opts)
	if err == nil {
		t.Fatal("missing repo accepted")
	}
	broken := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(broken.Root, nil, 0600))
	_, err = pendingDeputy(repo, broken, child)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, _, err = prepareDelegation(repo, broken, parent, child, opts.Allow, nil, opts)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	dir, err := state.Subdir(vocab.DelegationsSubdir, true)
	stateMust(t, err)
	stateMust(t, os.Chmod(dir, 0500))
	_, err = e.OpenDelegation(repo, opts)
	stateMust(t, os.Chmod(dir, 0700))
	if err == nil {
		t.Fatal("lease not durable")
	}
	if tip, err := RefOID(repo, child); err != nil || tip != "" {
		t.Fatal("failed open left a visible child", tip, err)
	}
	blocked, other := engineRepo(t)
	_, otherState, err := blocked.repository(other)
	stateMust(t, err)
	stateMust(t, os.MkdirAll(filepath.Join(otherState.Root, vocab.PolicyLockFile), 0700))
	if _, err = blocked.OpenDelegation(other, opts); err == nil {
		t.Fatal("unavailable lock ignored")
	}
}

func TestPublishDelegationErrors(t *testing.T) {
	_, repo, state, parent, opts := delegationParent(t)
	child := string(parent.TargetRef) + "--dep-aux"
	lease, branch, err := prepareDelegation(repo, state, parent, child, opts.Allow, opts.Protect, opts)
	stateMust(t, err)
	pending, err := pendingDeputy(repo, state, child)
	stateMust(t, err)
	bad := lease
	bad.CreatedTS = math.NaN()
	if _, err = publishDelegation(repo, state, pending, bad, branch); err == nil {
		t.Fatal("published invalid lease")
	}
	if _, err = publishDelegation(repo, state, filepath.Join(repo, "missing", "x"), lease, branch); err == nil {
		t.Fatal("ignored pending write error")
	}
	missing := filepath.Join(repo, "missing")
	if _, err = publishDelegation(missing, state, pending, lease, branch); err == nil {
		t.Fatal("prepared missing repository")
	}
	if err = saveDeputy(missing, state, lease.BaseSHA, lease, branch); err == nil {
		t.Fatal("missing parent ref")
	}
	stateRequireCode(t, saveDeputy(repo, state, "drift", lease, branch), "BRANCH_CAS_FAILED")
	broken := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(broken.Root, nil, 0600))
	stateRequireCode(t, saveDeputy(repo, broken, lease.BaseSHA, lease, branch), "BAD_STATE_PATH")
}
