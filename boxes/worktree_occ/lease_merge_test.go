package worktree_occ

import (
	"math"
	"os"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestOCCFinishMerge(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occfinishmerge.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 6 {
		t.Fatal("missing commit journal fixtures")
	}
	for _, raw := range cases {
		row := leaseObject(raw)
		s := NewState(t.TempDir(), "workspace")
		var initial worktree.DelegationLease
		leaseOK(t, DecodeRecord(leaseObject(row["input"]), &initial))
		leaseOK(t, SaveDelegation(s, initial))
		record := leaseObject(row["record"])
		err := FinishMerge(s, record)
		if code, ok := row["error"].(string); ok {
			leaseCode(t, err, code)
		} else {
			leaseOK(t, err)
		}
		stored, err := ReadDelegation(s, initial.DelegationID)
		leaseOK(t, err)
		actual, err := RecordMap(stored)
		leaseOK(t, err)
		if actual["state"] != row["state"] || actual["merged_oid"] != row["merged"] || actual["takeover_oid"] != row["takeover"] {
			t.Fatalf("unexpected result %+v", actual)
		}
		if row["error"] == nil {
			path, err := DelegationPath(s, initial.DelegationID, false)
			leaseOK(t, err)
			first, err := os.Stat(path)
			leaseOK(t, err)
			leaseOK(t, FinishMerge(s, record))
			second, err := os.Stat(path)
			leaseOK(t, err)
			if !os.SameFile(first, second) {
				t.Fatal("replay rewrote lease")
			}
			record["main_after"] = "different"
			if record["takeover"] == true {
				leaseCode(t, FinishMerge(s, record), "DRAFT_MISMATCH")
			} else {
				leaseCode(t, FinishMerge(s, record), "DELEGATION_REVOKED")
			}
		}
	}
}

func TestOCCEmptyDelegationLists(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occfinishmerge.json")
	leaseOK(t, err)
	var lease worktree.DelegationLease
	leaseOK(t, DecodeRecord(leaseObject(leaseObject(leaseList(fixture["cases"])[0])["input"]), &lease))
	lease.ReadPins, lease.Protect, lease.DirtyPaths = nil, nil, nil
	leaseOK(t, SaveDelegation(s, lease))
	loaded, err := ReadDelegation(s, lease.DelegationID)
	leaseOK(t, err)
	if loaded.ReadPins == nil || loaded.Protect == nil || loaded.DirtyPaths == nil {
		t.Fatal("default lists must be arrays")
	}
}

func TestOCCDelegationStorageFailure(t *testing.T) {
	root := t.TempDir()
	s := NewState(root, root)
	key := DelegationID("inst_dep_example")
	if err := FinishMerge(s, map[string]any{"delegation_id": key}); err == nil {
		t.Fatal("absent delegation accepted")
	}
	lease := worktree.DelegationLease{DelegationID: key, CreatedTS: math.NaN()}
	if err := SaveDelegation(s, lease); err == nil {
		t.Fatal("non-finite stamp accepted")
	}
	s = NewState(root+"/absent", "")
	if err := SaveDelegation(s, lease); err == nil {
		t.Fatal("missing parent accepted")
	}
}

func TestOCCMergeMissingTarget(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occfinishmerge.json")
	leaseOK(t, err)
	for _, i := range []int{0, 3} {
		row := leaseObject(leaseList(fixture["cases"])[i])
		var lease worktree.DelegationLease
		leaseOK(t, DecodeRecord(leaseObject(row["input"]), &lease))
		leaseOK(t, SaveDelegation(s, lease))
		path, err := DelegationPath(s, lease.DelegationID, false)
		leaseOK(t, err)
		before, err := os.Stat(path)
		leaseOK(t, err)
		record := leaseObject(row["record"])
		delete(record, "main_after")
		leaseCode(t, FinishMerge(s, record), "BAD_STATE_RECORD")
		after, err := os.Stat(path)
		leaseOK(t, err)
		if !os.SameFile(before, after) {
			t.Fatal("missing main_after mutated authorization")
		}
	}
}
