package worktree_occ

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCAdmission(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occadmission.json")
	leaseOK(t, err)
	var fixture struct {
		Cases []struct {
			Run                                        json.RawMessage
			Target, Pattern, Exclude, Available, Clear string
			Workers                                    [][]string
		}
	}
	leaseOK(t, json.Unmarshal(data, &fixture))
	if len(fixture.Cases) != 4 {
		t.Fatal("expected four scope checks")
	}
	for _, c := range fixture.Cases {
		s := NewState(t.TempDir(), "workspace")
		path, err := s.Subdir(vocab.RunLocksSubdir, true)
		leaseOK(t, err)
		leaseOK(t, os.WriteFile(path+"/run.json", c.Run, 0600))
		scopes, err := WorkerScopes(s, c.Target)
		if err != nil || !reflect.DeepEqual(scopes, c.Workers) {
			t.Fatal(scopes, err)
		}
		check := func(err error, code string) {
			t.Helper()
			if code == "" {
				leaseOK(t, err)
			} else {
				leaseCode(t, err, code)
			}
		}
		check(RequireClear(s, c.Target, "review", nil), c.Clear)
		check(RequireAvailable(s, map[string]any{"target_ref": c.Target}, []string{c.Pattern}, c.Exclude), c.Available)
	}
}

func TestOCCBrokenScopeSources(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	target := "refs/heads/topic"
	run := map[string]any{"target_ref": target, "run_id": "run", "slices": map[string]any{"one": map[string]any{"lease": map[string]any{
		"state": "SUBMITTED", "lease_id": "L", "write_scope": []string{"../unsafe"},
	}}}}
	leaseOK(t, s.SaveRun(run))
	_, err := WorkerScopes(s, target)
	leaseCode(t, err, "INVALID_SCOPE")
	leaseCode(t, RequireAvailable(s, run, []string{"safe"}, ""), "INVALID_SCOPE")
	s = NewState(t.TempDir(), "workspace")
	leaseOK(t, os.Symlink(s.Common, s.Root))
	_, err = WorkerScopes(s, target)
	leaseCode(t, err, "BAD_STATE_PATH")
	_, err = OccupiedScopes(s, target, nil)
	leaseCode(t, err, "BAD_STATE_PATH")
	leaseCode(t, RequireClear(s, target, "review", nil), "BAD_STATE_PATH")
	leaseCode(t, RequireClear(s, target, "review", []map[string]any{}), "BAD_STATE_PATH")
	if err := RequireAvailable(s, map[string]any{"target_ref": "refs/heads/topic--dep-x"}, []string{"src"}, ""); err == nil {
		t.Fatal("missing active branch allowed")
	}
	s = NewState(t.TempDir(), "workspace")
	if _, err := s.Subdir(vocab.RunLocksSubdir, true); err != nil {
		t.Fatal(err)
	}
	leaseOK(t, os.Symlink(s.Common, s.Root+"/"+vocab.DelegationsSubdir))
	if _, err := OccupiedScopes(s, target, nil); err == nil {
		t.Fatal("invalid delegation directory accepted")
	}
}

func TestOCCDelegationReservation(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	id := "inst_dep_demo"
	key := DelegationID(id)
	lease := worktree.DelegationLease{DelegationID: key, ParentBranch: "feat/task", ParentInstanceID: "p", ParentContractVersion: 1,
		ChildBranch: "feat/task--dep-x", ChildInstanceID: id, BaseSHA: "abc", Generation: 1, State: worktree.DelegationActive,
		WriteScope: []string{"src/**"}, Protect: []string{}, ReadPins: []worktree.ReadPin{}, DirtyPaths: []string{}}
	leaseOK(t, SaveDelegation(s, lease))
	target := "refs/heads/feat/task"
	child := target + "--dep-x"
	branch, err := InstancePath(s, child, true)
	leaseOK(t, err)
	leaseOK(t, WriteJSON(branch, map[string]any{"instance_id": id, "target_ref": child, "contract": map[string]any{"base_ref": target}}))
	leaseCode(t, RequireClear(s, target, "review", nil), "OPEN_LEASES")
	occupied, err := OccupiedScopes(s, target, []string{key})
	if err != nil || len(occupied) != 1 {
		t.Fatal("lost parent reservation", err, occupied)
	}
	lease.WriteScope = []string{"../bad"}
	leaseOK(t, SaveDelegation(s, lease))
	if _, err := OccupiedScopes(s, target, nil); err == nil {
		t.Fatal("bad delegated scope accepted")
	}
}
