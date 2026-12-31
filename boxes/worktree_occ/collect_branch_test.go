package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestCollectBranchContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_collect.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Apply    bool
			Branches []any
			Removed  []string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, _ := journalScenario(t)
	snap := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/orphan", "inst_orphan")
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	pending := map[string]bool{string(snap.TargetRef): true}
	inventory := map[string]any{}
	if err := CollectBranchSnapshots(repo, state, inventory, false, nil, pending); err != nil || len(inventory) != 0 {
		t.Fatalf("pending %v %v", inventory, err)
	}
	if err := CollectBranchSnapshots(filepath.Join(repo, "absent"), state, inventory, false, nil, nil); err == nil {
		t.Fatal("missing repo")
	}
	for _, c := range f.Cases {
		inventory = map[string]any{"branches": []any{}, "removed_branches": []string{}}
		if err := CollectBranchSnapshots(repo, state, inventory, c.Apply, nil, nil); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(inventory["branches"], c.Branches) || !slices.Equal(inventory["removed_branches"].([]string), c.Removed) {
			t.Fatalf("inventory %#v", inventory)
		}
	}
	if ok, err := collectOrphan(repo, state, snap, nil); ok || err != nil {
		t.Fatalf("deleted again %v %v", ok, err)
	}
}

func TestRegistrationRecovery(t *testing.T) {
	repo, state, _ := journalScenario(t)
	d := journalDelegation(t, state, "ACTIVE")
	d.Generation = 1
	if err := SaveDelegation(state, d); err != nil {
		t.Fatal(err)
	}
	target := vocab.HeadsPrefix + d.ChildBranch
	instance, err := InstancePath(state, target, true)
	if err != nil {
		t.Fatal(err)
	}
	pending := strings.TrimSuffix(instance, ".json") + ".pending"
	path, err := DelegationPath(state, d.DelegationID, true)
	if err != nil {
		t.Fatal(err)
	}
	record, err := ReadJSON(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := RecoverOpen(repo, state, pending); err != nil {
		t.Fatal(err)
	}
	marker(t, pending, record)
	journalGit(t, repo, "update-ref", target, "HEAD")
	journalError(t, RecoverOpen(repo, state, pending), "BRANCH_CAS_FAILED")
	existsJournal(t, pending, true)
	sha := journalGit(t, repo, "rev-parse", "HEAD")
	record["base_sha"] = sha
	marker(t, pending, record)
	journalError(t, RecoverOpen(repo, state, pending), "DELEGATION_MISMATCH")
	marker(t, path, record)
	if err := RecoverOpen(repo, state, pending); err != nil {
		t.Fatal(err)
	}
	existsJournal(t, path, false)
	existsJournal(t, pending, false)
	marker(t, pending, record)
	if err := RecoverOpen(repo, state, pending); err != nil {
		t.Fatal(err)
	}
	existsJournal(t, pending, false)
	marker(t, pending, record)
	record["state"] = "ESCALATED"
	record["generation"] = 2
	marker(t, path, record)
	if err := RecoverOpen(repo, state, pending); err != nil {
		t.Fatal(err)
	}
	existsJournal(t, path, true)
	marker(t, pending, record)
	journalError(t, RecoverOpen(repo, state, pending), "DELEGATION_MISMATCH")
	record["state"] = "ACTIVE"
	record["generation"] = 1
	marker(t, pending, record)
	marker(t, path, []any{})
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("unreadable store")
	}
	marker(t, path, map[string]any{})
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("invalid lease")
	}
	marker(t, path, record)
	if err := os.Symlink(instance, instance); err != nil {
		t.Fatal(err)
	}
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("invalid instance link")
	}
	if err := os.Remove(instance); err != nil {
		t.Fatal(err)
	}
	marker(t, pending, map[string]any{})
	inventory := map[string]any{}
	if err := recoverRegistrations(repo, state, inventory); err != nil {
		t.Fatal(err)
	}
	if len(inventory["warnings"].([]any)) != 1 {
		t.Fatalf("warnings %v", inventory)
	}
}

func TestCollectRecheck(t *testing.T) {
	repo, state, _ := journalScenario(t)
	d := journalDelegation(t, state, "ESCALATED")
	target := vocab.HeadsPrefix + d.ChildBranch
	child := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), d.ChildInstanceID)
	child.Contract.BaseRef = vocab.HeadsPrefix + d.ParentBranch
	if err := SaveBranchSnapshot(state, child, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	seen := []bool{}
	keep := func(lease worktree.DelegationLease, recheck bool) (bool, error) {
		if lease.DelegationID != d.DelegationID {
			t.Fatal(lease)
		}
		seen = append(seen, recheck)
		return recheck, nil
	}
	if err := CollectBranchSnapshots(repo, state, map[string]any{}, true, keep, nil); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(seen, []bool{false, true}) {
		t.Fatal(seen)
	}
	sentinel := errors.New("abort recheck")
	err := CollectBranchSnapshots(repo, state, map[string]any{}, true, func(_ worktree.DelegationLease, recheck bool) (bool, error) {
		if recheck {
			return false, sentinel
		}
		return false, nil
	}, nil)
	if !errors.Is(err, sentinel) {
		t.Fatal("missing recheck failure", err)
	}
	child.Contract.DelegationID = &d.DelegationID
	child.InstanceID = "other"
	if _, err := branchReclaimable(repo, state, child, keep, false); err == nil {
		t.Fatal("wrong owner")
	}
}

func TestCollectStateErrors(t *testing.T) {
	repo, state, _ := journalScenario(t)
	bad := NewState(filepath.Join(repo, "file"), "")
	var snap worktree.BranchInstanceSnapshot
	if ok, err := collectOrphan(repo, bad, snap, nil); err == nil || ok {
		t.Fatal("missing policy lock ignored")
	}
	for _, apply := range []bool{true, false} {
		if err := CollectBranchSnapshots(repo, bad, map[string]any{}, apply, nil, nil); err == nil {
			t.Fatal("invalid state")
		}
	}
	dir, err := state.Subdir(vocab.DelegationBranchesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, filepath.Join(dir, "wrong.pending"), map[string]any{})
	lock := filepath.Join(state.Root, vocab.PolicyLockFile)
	if err := os.Mkdir(lock, 0700); err != nil {
		t.Fatal(err)
	}
	if err := recoverRegistrations(repo, state, map[string]any{}); err == nil {
		t.Fatal("invalid lock ignored")
	}
	if err := os.Chmod(dir, 0100); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if err := recoverRegistrations(repo, state, map[string]any{}); err == nil {
		t.Fatal("scan error ignored")
	}
	snap = snapshot.NewBranchInstanceSnapshot("refs/heads/feat/orphan", "inst_orphan")
	runs, err := state.Subdir(vocab.RunLocksSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, filepath.Join(runs, "bad.json"), []any{})
	if ok, err := branchReclaimable(repo, state, snap, nil, false); err == nil || ok {
		t.Fatal("invalid run ignored")
	}
	empty := t.TempDir()
	journalGit(t, empty, "init", "-q", "-b", "feat/orphan")
	if ok, err := branchReclaimable(empty, state, snap, nil, false); err != nil || ok {
		t.Fatal("unborn branch removed", err)
	}
}

func TestRegistrationBoundaries(t *testing.T) {
	repo, state, _ := journalScenario(t)
	d := journalDelegation(t, state, "ACTIVE")
	d.Generation = 1
	if err := SaveDelegation(state, d); err != nil {
		t.Fatal(err)
	}
	instance, err := InstancePath(state, vocab.HeadsPrefix+d.ChildBranch, true)
	if err != nil {
		t.Fatal(err)
	}
	pending := strings.TrimSuffix(instance, ".json") + ".pending"
	path, err := DelegationPath(state, d.DelegationID, true)
	if err != nil {
		t.Fatal(err)
	}
	record, err := ReadJSON(path)
	if err != nil {
		t.Fatal(err)
	}
	record["child_branch"] = "main"
	marker(t, pending, record)
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("invalid child accepted")
	}
	record["child_branch"] = d.ChildBranch
	marker(t, pending, record)
	bad := NewState(filepath.Join(repo, "file"), "")
	if err := RecoverOpen(repo, bad, pending); err == nil {
		t.Fatal("invalid instance path accepted")
	}
	dir := filepath.Dir(path)
	if err := os.Chmod(dir, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("unlink failure hidden")
	}
	existsJournal(t, pending, true)
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(dir, dir+".saved"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(dir, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := RecoverOpen(repo, state, pending); err == nil {
		t.Fatal("invalid delegation path ignored")
	}
}
