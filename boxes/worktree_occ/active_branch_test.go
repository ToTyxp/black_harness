package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestActiveBranchContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_active_branch.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Target, Op, Code string }
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	repo := t.TempDir()
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	for _, c := range f.Cases {
		switch c.Op {
		case "active":
			_, err = CheckActiveBranch(repo, state, c.Target)
		case "configure":
			_, err = ordinaryContract(c.Target, snapshot.DefaultBranchContract())
		default:
			t.Fatal(c.Op)
		}
		journalError(t, err, c.Code)
	}
	c := snapshot.DefaultBranchContract()
	c.Protect = []string{"a", "b", "a"}
	got, err := ordinaryContract("topic", c)
	if err != nil || !slices.Equal(got.Protect, []string{"a", "b"}) || len(c.Protect) != 3 {
		t.Fatalf("patterns %v, %v", got, err)
	}
	c.Protect = []string{""}
	_, err = ordinaryContract("topic", c)
	journalError(t, err, "BAD_BRANCH_CONTRACT")
	c = snapshot.DefaultBranchContract()
	n := vocab.IntegerOf(-1)
	c.MaxAttempts = &n
	_, err = ordinaryContract("topic", c)
	journalError(t, err, "BAD_BRANCH_CONTRACT")
}

func TestActiveBranchIdentity(t *testing.T) {
	repo, _, left, _, _ := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	const ref = "refs/heads/feat/topic"
	const target = "refs/heads/feature"
	code := "codex"
	old := snapshot.NewBranchInstanceSnapshot(target, "old")
	parent := snapshot.NewBranchInstanceSnapshot(ref, "inst_0123456789abcdef0123456789abcdef")
	parent.Coordinator = code
	parent.Contract.Gate = "check"
	if who, err := resolveCoordinator(state, nil, vocab.MainRef, nil, false); err != nil || who != "agy" {
		t.Fatalf("%q %v", who, err)
	}
	_, err := resolveCoordinator(state, nil, ref, &code, false)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	_, err = resolveCoordinator(state, &old, vocab.MainRef, &code, false)
	journalError(t, err, "COORDINATOR_IMMUTABLE")
	bad := "bad"
	_, err = resolveCoordinator(state, nil, vocab.MainRef, &bad, false)
	journalError(t, err, "BAD_COORDINATOR")
	journalError(t, checkBaseChain(repo, state, target, "refs/heads/to--dep-pic"), "DELEGATION_DEPTH_EXCEEDED")
	journalError(t, checkBaseChain(repo, state, target, "refs/heads/FEATURE"), "BASE_BRANCH_CYCLE")
	journalError(t, checkBaseChain(repo, state, target, ref), "BASE_BRANCH_MISSING")
	noRepo := filepath.Join(repo, "none")
	journalError(t, checkBaseChain(noRepo, state, target, ref), "GIT_FAILED")
	journalGit(t, repo, "branch", "feat/topic", left)
	if err := checkBaseChain(repo, state, target, ref); err != nil {
		t.Fatal(err)
	}
	if err := SaveBranchSnapshot(state, parent, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	if snap, err := LoadBranchSnapshot(state, ref); err != nil || snap == nil {
		t.Fatalf("round trip %#v: %#v", parent, err)
	}
	if err := checkBaseChain(repo, state, target, ref); err != nil {
		t.Fatal(err)
	}
	if who, err := resolveCoordinator(state, &old, ref, nil, true); err != nil || who != code {
		t.Fatalf("parent %q %v", who, err)
	}
	_, err = resolveCoordinator(state, &old, ref, nil, false)
	journalError(t, err, "COORDINATOR_MISMATCH")
	_, err = CheckActiveBranch(repo, state, ref)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	_, err = CheckActiveBranch(noRepo, state, ref)
	journalError(t, err, "GIT_FAILED")
	wt := ChildPath(state, ref)
	journalGit(t, repo, "worktree", "add", "-q", wt, "feat/topic")
	if active, err := CheckActiveBranch(repo, state, ref); err != nil || active.InstanceID != "inst_0123456789abcdef0123456789abcdef" {
		t.Fatalf("registered %v %v", active, err)
	}
	dir, err := state.Subdir(vocab.MergesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	pending := filepath.Join(dir, ".x.pending")
	record := map[string]any{"target_ref": ref, "instance_id": "inst_0123456789abcdef0123456789abcdef", "main_after": left, "main_before": left, "verified_sha": left}
	marker(t, pending, record)
	journalError(t, checkBaseChain(repo, state, target, ref), "BASE_BRANCH_SEALED")
	_, err = unsealedBranch(repo, state, ref, true)
	journalError(t, err, "BRANCH_INSTANCE_SEALED")
	marker(t, pending, []any{})
	if err := checkBaseChain(repo, state, target, ref); err == nil {
		t.Fatal("invalid pending ignored")
	}
	if _, err := unsealedBranch(repo, state, ref, true); err == nil {
		t.Fatal("pending error hidden")
	}
	sha := vocab.CommitOID(left)
	parent.MergedVerifiedSHA = &sha
	if err := SaveBranchSnapshot(state, parent, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	_, err = CheckActiveBranch(repo, state, ref)
	journalError(t, err, "BRANCH_INSTANCE_SEALED")
	invalid := NewState(filepath.Join(repo, "file"), "")
	if _, err := unsealedBranch(repo, invalid, ref, false); err == nil {
		t.Fatal("invalid state accepted")
	}
	if _, err := resolveCoordinator(invalid, nil, ref, nil, false); err == nil {
		t.Fatal("invalid parent accepted")
	}
	empty := t.TempDir()
	journalGit(t, empty, "init", "-q", "-b", "other")
	journalError(t, checkBaseChain(empty, state, target, vocab.MainRef), "MAIN_BRANCH_MISSING")
}

func journalDelegation(t *testing.T, state *State, stateName worktree.DelegationState) worktree.DelegationLease {
	t.Helper()
	d := worktree.DelegationLease{
		DelegationID: DelegationID("inst_dep_demo"), ParentBranch: "feat/task", ParentInstanceID: "inst_parent", ParentContractVersion: 1,
		ChildBranch: "feat/task--dep-x", ChildInstanceID: "inst_dep_demo", BaseSHA: strings.Repeat("a", 40), Generation: 2, State: stateName,
		WriteScope: []string{"src/**"}, ReadPins: []worktree.ReadPin{}, Protect: []string{}, DirtyPaths: []string{}, CreatedTS: 1, UpdatedTS: 2,
	}
	if err := SaveDelegation(state, d); err != nil {
		t.Fatalf("save lease: %#v", err)
	}
	return d
}

func TestActiveBranchRevocation(t *testing.T) {
	repo, _, _, _, _ := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	d := journalDelegation(t, state, "ESCALATED")
	target := vocab.HeadsPrefix + d.ChildBranch
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), d.ChildInstanceID)
	snap.Contract.BaseRef = vocab.HeadsPrefix + d.ParentBranch
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatalf("store snapshot: %#v", err)
	}
	_, err := CheckActiveBranch(repo, state, target)
	journalError(t, err, "DELEGATION_REVOKED")
}
