package securityguard

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/guard"
)

type fixtureBinding struct {
	guard.BranchBindingLookup
	status *guard.BranchWorktreeStatus
	err    error
}

func (b fixtureBinding) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	return b.status, b.err
}

func TestGuardBindingContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_binding.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Child, Delegation, Action string }
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		status := guard.NewBranchWorktreeStatus(tc.Child, true)
		status.DelegationID = tc.Delegation
		got, err := branchStatus(fixtureBinding{status: &status}, "/repo", "feat/topic")
		if (err == nil) != (tc.Action == "allow") || err == nil && got.ChildWT != tc.Child {
			t.Fatalf("%+v got %+v, %v", tc, got, err)
		}
	}
}
func TestGuardDeputyStatus(t *testing.T) {
	lock := guard.SubagentLock{Role: guard.RoleDeputy, Repo: "/repo", Branch: "feat/topic--dep-helper", ParentBranch: "feat/topic", Generation: 2, DelegationID: "d"}
	status := guard.NewBranchWorktreeStatus("/root/.bbx-worktrees-test/children/delegations/child", true)
	status.DelegationID = "d"
	status.DelegationGeneration = 2
	status.DelegationParentRef = "refs/heads/feat/topic"
	status.DelegationState = "ACTIVE"
	binding := fixtureBinding{status: &status}
	got, err := deputyStatus(binding, lock)
	if err != nil || got.ChildWT != status.ChildWT {
		t.Fatal(got, err)
	}
	for _, provider := range []guard.BranchBindingLookup{nil, fixtureBinding{}, fixtureBinding{status: &status, err: errors.New("offline")}} {
		if _, err := deputyStatus(provider, lock); err == nil || err.Error() != "Branch has no verifiable worktree binding." {
			t.Fatal(err)
		}
	}
	status.DelegationGeneration++
	if _, err := deputyStatus(binding, lock); !errors.Is(err, os.ErrPermission) || err.Error() != "Deputy delegation is no longer active at this generation." {
		t.Fatal(err)
	}
	status.Registered = false
	if _, err := deputyStatus(binding, lock); err == nil || err.Error() != "Deputy lock differs from the registered delegation." {
		t.Fatal(err)
	}
	lock.ParentBranch = ""
	if _, err := deputyStatus(binding, lock); err == nil {
		t.Fatal("invalid parent accepted")
	}
}
func TestBranchScopeFailure(t *testing.T) {
	bad := []string{"../outside"}
	if _, err := writeScope(guard.SubagentLock{Protect: bad}, guard.BranchWorktreeStatus{}); err == nil {
		t.Fatal("lock invalid")
	}
	for _, status := range []guard.BranchWorktreeStatus{
		{Protect: bad}, {AllowedScope: bad}, {ActiveDelegationScopes: [][]string{bad}},
	} {
		if _, err := writeScope(guard.SubagentLock{}, status); err == nil {
			t.Fatal("invalid binding accepted")
		}
	}
	dir := t.TempDir()
	loop := filepath.Join(dir, "loop")
	if err := os.Symlink(loop, loop); err != nil {
		t.Fatal(err)
	}
	if validBoundWorktree("/repo", guard.NewBranchWorktreeStatus(loop, true)) {
		t.Fatal("unverifiable loop accepted")
	}
}
