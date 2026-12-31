package integration

import (
	"errors"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type fixedBranchLookup struct {
	branch  snapshot.BranchInstanceSnapshot
	missing error
}

func (f fixedBranchLookup) ActiveBranch(repo, branch string) (snapshot.BranchInstanceSnapshot, error) {
	if repo != "/r" || branch != string(f.branch.TargetRef) {
		return snapshot.BranchInstanceSnapshot{}, f.missing
	}
	return f.branch, nil
}
func (f fixedBranchLookup) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	if _, err := f.ActiveBranch(repo, branch); err != nil {
		return nil, nil
	}
	status := guard.NewBranchWorktreeStatus("/child", true)
	status.ActiveWorkerScopes = [][]string{{"one/**"}, {"two/**", "three/**"}}
	return &status, nil
}
func (f fixedBranchLookup) RunMatchesBranch(repo, runID, branch string, requiredProtect []string, patch *guard.SlicePatch) (bool, error) {
	if _, err := f.ActiveBranch(repo, branch); err != nil {
		return false, err
	}
	return runID == "r1" && len(requiredProtect) == 1 && requiredProtect[0] == "keep" && patch != nil && patch.SliceID == "s1" && patch.Patch["state"] == "ready", nil
}

func TestGuardPortHandoff(t *testing.T) {
	ref, err := vocab.ParseBranchRef("refs/heads/demo", true, "branch")
	if err != nil {
		t.Fatal(err)
	}
	missing := errors.New("unknown branch")
	var lookup guard.BranchBindingLookup = fixedBranchLookup{snapshot.NewBranchInstanceSnapshot(ref, "i"), missing}
	b, err := lookup.ActiveBranch("/r", string(ref))
	if err != nil || b.InstanceID != "i" || b.Contract.BaseRef != vocab.MainRef {
		t.Fatal(b, err)
	}
	wt, err := lookup.ResolveChildWorktree("/r", string(ref))
	if err != nil || wt == nil || wt.BaseRef != b.Contract.BaseRef || len(wt.ActiveWorkerScopes) != 2 || wt.ActiveWorkerScopes[1][1] != "three/**" {
		t.Fatal(wt, err)
	}
	patch := &guard.SlicePatch{SliceID: "s1", Patch: map[string]any{"state": "ready"}}
	if ok, err := lookup.RunMatchesBranch("/r", "r1", string(ref), []string{"keep"}, patch); err != nil || !ok {
		t.Fatal(ok, err)
	}
	if ok, err := lookup.RunMatchesBranch("/r", "r1", string(ref), []string{"keep"}, nil); err != nil || ok {
		t.Fatal(ok, err)
	}
	if ok, err := lookup.RunMatchesBranch("/r", "r1", "absent", nil, nil); !errors.Is(err, missing) || ok {
		t.Fatal(ok, err)
	}
}
