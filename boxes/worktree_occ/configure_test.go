package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestBranchConfigureContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_branch_configure.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Target string
		Cases  []struct {
			Goal, Coordinator string
			Request           *string
			Version           int
			Reset, Same       bool
			Protect, Unique   []string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, _ := journalScenario(t)
	last := ""
	for _, c := range f.Cases {
		contract := snapshot.DefaultBranchContract()
		contract.Goal = c.Goal
		contract.Protect = c.Protect
		got, err := BranchConfigure(repo, state, f.Target, contract, worktree.BranchConfigureOptions{Reset: c.Reset, Coordinator: c.Request})
		if err != nil || got.InstanceID == "" || (got.InstanceID == last) != c.Same || got.Coordinator != c.Coordinator || got.ContractVersion != c.Version || !slices.Equal(got.Contract.Protect, c.Unique) {
			t.Fatalf("%+v: %+v %#v", c, got, err)
		}
		repeated, err := BranchConfigure(repo, state, f.Target, contract, worktree.BranchConfigureOptions{})
		if err != nil || repeated.InstanceID != got.InstanceID || repeated.ContractVersion != got.ContractVersion {
			t.Fatalf("non-idempotent %#v %#v", repeated, err)
		}
		last = got.InstanceID
	}
}

func TestConfigureRecoveryBoundary(t *testing.T) {
	repo, state, _ := journalScenario(t)
	target := "refs/heads/feat/task"
	cfg := snapshot.DefaultBranchContract()
	opts := worktree.BranchConfigureOptions{}
	_, err := BranchConfigure(repo, state, target+"--dep-x", cfg, opts)
	journalError(t, err, "DELEGATION_MANAGED")
	_, err = BranchConfigure(repo, NewState(filepath.Join(repo, "file"), ""), target, cfg, opts)
	if err == nil {
		t.Fatal("unlocked configuration")
	}
	_, err = BranchConfigure(filepath.Join(repo, "absent"), state, target, cfg, opts)
	journalError(t, err, "GIT_FAILED")
	cfg.BaseRef = "refs/heads/feat/missing"
	_, err = BranchConfigure(repo, state, target, cfg, opts)
	journalError(t, err, "BASE_BRANCH_MISSING")
	cfg.BaseRef = vocab.MainRef
	bad := "bad"
	_, err = BranchConfigure(repo, state, target, cfg, worktree.BranchConfigureOptions{Coordinator: &bad})
	journalError(t, err, "BAD_COORDINATOR")
	first, err := BranchConfigure(repo, state, target, cfg, opts)
	if err != nil {
		t.Fatal(err)
	}
	spec := true
	opts.BaseSpecified = &spec
	cfg.BaseRef = "refs/heads/feat/other"
	_, err = BranchConfigure(repo, state, target, cfg, opts)
	journalError(t, err, "BASE_BRANCH_IMMUTABLE")
	cfg.BaseRef = vocab.MainRef
	leases := journalDelegation(t, state, "ACTIVE")
	leases.ParentInstanceID = first.InstanceID
	leases.ParentContractVersion = first.ContractVersion
	leases.Generation = 1
	if err := SaveDelegation(state, leases); err != nil {
		t.Fatal(err)
	}
	child := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(vocab.HeadsPrefix+leases.ChildBranch), leases.ChildInstanceID)
	child.Contract.BaseRef = target
	if err := SaveBranchSnapshot(state, child, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	if leases.ParentBranch != vocab.ShortBranchName(target) {
		t.Fatal("invalid lease fixture")
	}
	if err := requireContractChange(state, target, &first, first.Contract); err != nil {
		t.Fatal(err)
	}
	cfg.Goal = "changed"
	_, err = BranchConfigure(repo, state, target, cfg, opts)
	journalError(t, err, "OPEN_LEASES")
	dir, err := state.Subdir(vocab.RunLocksSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, filepath.Join(dir, "corrupt.json"), []any{})
	opts.Reset = true
	if _, err = BranchConfigure(repo, state, target, cfg, opts); err == nil {
		t.Fatal("reset accepted unreadable lease state")
	}
}

func TestConfigureOccupiedChild(t *testing.T) {
	repo, state, _ := journalScenario(t)
	const target = "refs/heads/feat/other"
	child := ChildPath(state, target)
	if err := os.MkdirAll(filepath.Dir(child), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(child, []byte("occupied"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := BranchConfigure(repo, state, target, snapshot.DefaultBranchContract(), worktree.BranchConfigureOptions{}); err == nil {
		t.Fatal("overwrote occupied child")
	}
}
