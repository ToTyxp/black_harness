package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestMergeScopeContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_merge_scope.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Target, Dest, Code string }
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	for _, c := range f.Cases {
		m := mergeRequest{target: c.Target, subbranch: true}
		journalError(t, m.checkDestination(c.Dest), c.Code)
		if err := m.checkDestination("refs/heads/feat/base"); err != nil {
			t.Fatal(err)
		}
		m.subbranch = false
		journalError(t, m.checkDestination("refs/heads/feat/base"), "SUBBRANCH_USE_MERGE_BRANCH")
	}
}

func TestParentScopeOwner(t *testing.T) {
	_, state, j := journalScenario(t)
	d := journalDelegation(t, state, "ESCALATED")
	oid := j.Record["verified_sha"].(string)
	d.MergedOID = &oid
	d.State = "ABSORBED"
	previous := map[string]any{"delegation_id": d.DelegationID, "delegation_generation": d.Generation, "instance_id": d.ChildInstanceID, "parent_instance_id": d.ParentInstanceID,
		"target_ref": vocab.HeadsPrefix + d.ChildBranch, "dest_ref": vocab.HeadsPrefix + d.ParentBranch, "main_after": oid}
	if owner, err := parentScopeOwner(state, &d, previous); err != nil || owner != &d {
		t.Fatal(owner, err)
	}
	_, err := parentScopeOwner(state, nil, previous)
	journalError(t, err, "DELEGATION_REVOKED")
	d.Generation++
	_, err = parentScopeOwner(state, &d, previous)
	journalError(t, err, "DELEGATION_MISMATCH")
	d.State = "ACTIVE"
	if owner, err := parentScopeOwner(state, &d, nil); err != nil || owner == nil {
		t.Fatal(owner, err)
	}
	if owner, err := parentScopeOwner(state, nil, nil); err != nil || owner != nil {
		t.Fatal(owner, err)
	}
	previous["delegation_id"] = "unknown"
	if _, err := parentScopeOwner(state, nil, previous); err == nil {
		t.Fatal("missing receipt owner accepted")
	}
}

func delegatedMerge(t *testing.T, state *State, oid string) (worktree.DelegationLease, worktree.BranchInstanceSnapshot) {
	t.Helper()
	d := journalDelegation(t, state, "ESCALATED")
	d.FrozenDraftSHA = &oid
	if err := SaveDelegation(state, d); err != nil {
		t.Fatal(err)
	}
	child := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(vocab.HeadsPrefix+d.ChildBranch), d.ChildInstanceID)
	child.Contract.BaseRef = vocab.HeadsPrefix + d.ParentBranch
	if err := SaveBranchSnapshot(state, child, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	active, err := LoadBranchSnapshot(state, string(child.TargetRef))
	if err != nil || active == nil {
		t.Fatal("delegated child", err)
	}
	return d, *active
}

func TestDelegatedMergeClaim(t *testing.T) {
	repo, state, j := journalScenario(t)
	tip := j.Record["verified_sha"].(string)
	d, child := delegatedMerge(t, state, tip)
	m := mergeRequest{target: string(child.TargetRef), verified: tip, takeover: true}
	_, err := m.delegation(repo, state, &child, nil)
	journalError(t, err, "DRAFT_MISMATCH")
	journalGit(t, repo, "update-ref", DraftRef(d), tip)
	if owner, err := m.delegation(repo, state, &child, nil); err != nil || owner.DelegationID != d.DelegationID {
		t.Fatal(owner, err)
	}
	_, err = m.delegation(repo, state, &child, map[string]any{"takeover": false})
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	_, err = m.delegation(repo, state, &child, map[string]any{"takeover": true})
	journalError(t, err, "DELEGATION_MISMATCH")
	_, err = m.delegation(filepath.Join(repo, "missing"), state, &child, nil)
	journalError(t, err, "GIT_FAILED")
	m.verified = "wrong"
	_, err = m.delegation(repo, state, &child, nil)
	journalError(t, err, "DRAFT_MISMATCH")
	if _, err := m.delegation(repo, NewState(filepath.Join(repo, "file"), ""), &child, nil); err == nil {
		t.Fatal("unreadable delegation")
	}
	m.takeover = false
	_, err = m.delegation(repo, state, &child, nil)
	journalError(t, err, "DELEGATION_REVOKED")
	child.InstanceID = "other"
	if _, err := m.delegation(repo, state, &child, nil); err == nil {
		t.Fatal("wrong instance")
	}
}

func siblingRuns(d worktree.DelegationLease) RunsByTarget {
	target := vocab.HeadsPrefix + d.ChildBranch
	row := map[string]any{"lease_id": "L", "request_id": "R", "instance_id": d.ChildInstanceID, "run_id": "r", "slice_id": "one", "generation": 1, "branch": d.ChildBranch, "state": "UNKNOWN", "write_scope": []any{"src/**"}, "read_pins": []any{}}
	return RunsByTarget{target: {"r": {"run_id": "r", "target_ref": target, "slices": map[string]any{"one": map[string]any{"lease": row}}}}}
}

func TestSiblingMergeScopes(t *testing.T) {
	repo, state, _ := journalScenario(t)
	d := journalDelegation(t, state, "ACTIVE")
	d.Generation = 1
	if err := SaveDelegation(state, d); err != nil {
		t.Fatal(err)
	}
	dest := vocab.HeadsPrefix + d.ParentBranch
	if err := requireParentClear(state, dest, &d, nil); err != nil {
		t.Fatal(err)
	}
	if err := requireParentClear(state, "refs/heads/feat/other", nil, RunsByTarget{}); err != nil {
		t.Fatal(err)
	}
	other := d
	other.DelegationID = "another"
	journalError(t, requireParentClear(state, dest, &other, nil), "OPEN_LEASES")
	other.ParentInstanceID = "other"
	if yes, err := conflictingSibling(state, other, d, nil); err != nil || !yes {
		t.Fatal(yes, err)
	}
	other = d
	other.DelegationID = "other"
	other.WriteScope = []string{"unrelated/**"}
	runs := siblingRuns(d)
	if yes, err := conflictingSibling(state, other, d, runs); err != nil || !yes {
		t.Fatalf("unknown sibling %t %v", yes, err)
	}
	if yes, err := conflictingSibling(state, other, d, nil); err != nil || yes {
		t.Fatalf("disjoint sibling %t %v", yes, err)
	}
	journalError(t, requireParentClear(state, vocab.HeadsPrefix+d.ChildBranch, &d, runs), "OPEN_LEASES")
	other.WriteScope = []string{"../bad"}
	journalError(t, requireParentClear(state, dest, &other, nil), "INVALID_SCOPE")
	other.WriteScope = []string{"unrelated/**"}
	d.ChildBranch = "main"
	if _, err := conflictingSibling(state, other, d, nil); err == nil {
		t.Fatal("main sibling")
	}
	bad := NewState(filepath.Join(repo, "file"), "")
	if err := requireParentClear(bad, dest, &d, nil); err == nil {
		t.Fatal("invalid run state")
	}
	if err := requireParentClear(bad, dest, &d, RunsByTarget{}); err == nil {
		t.Fatal("invalid lease state")
	}
}
