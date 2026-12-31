package worktree_occ

import (
	"bbx-go/vocab"
	"os"
	"testing"
)

func TestOCCPoolLost(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occpoollost.json")
	leaseOK(t, err)
	run := leaseObject(fixture["run"])
	leaseOK(t, s.SaveRun(run))
	unlock, err := s.Locks().SliceLock("run", "two", false)
	leaseOK(t, err)
	leaseCode(t, PoolLost(s, "pool", "two"), "SLICE_LOCK_BUSY")
	unlock()
	saved, err := s.Run("run", true)
	leaseOK(t, err)
	if leaseObject(leaseObject(leaseObject(saved["slices"])["one"])["lease"])["state"] != "ACTIVE" {
		t.Fatal("partial loss published")
	}
	leaseOK(t, PoolLost(s, "pool", "two"))
	leaseOK(t, PoolLost(s, "pool", "two"))
	saved, err = s.Run("run", true)
	leaseOK(t, err)
	rows := leaseList(fixture["cases"])
	if len(rows) != 4 {
		t.Fatal("incomplete pool-loss examples")
	}
	for _, raw := range rows {
		c := leaseObject(raw)
		item := leaseObject(leaseObject(saved["slices"])[leaseText(c["slice"])])
		row := leaseObject(item["lease"])
		if row["state"] != c["state"] || row["pool_instance_id"] != c["pool"] || leaseText(row["detail"]) != c["detail"] {
			t.Fatalf("got %v, want %v", row, c)
		}
	}
}

func TestOCCRetireReported(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occpending.json")
	leaseOK(t, err)
	run := leaseObject(fixture["run"])
	leaseOK(t, s.SaveRun(run))
	target := leaseText(run["target_ref"])
	scope := s.Locks()
	release, err := scope.PolicyLock()
	leaseOK(t, err)
	defer release()
	leaseOK(t, RetireReportedAbsorbed(scope, target, "I", "run"))
	lock, err := s.Locks().SliceLock("run", "three", false)
	leaseOK(t, err)
	leaseCode(t, RetireReportedAbsorbed(scope, target, "I", ""), "SLICE_LOCK_BUSY")
	lock()
	leaseOK(t, RetireReportedAbsorbed(scope, target, "I", ""))
	leaseOK(t, retireReceipts(scope, "run", []string{"three"}))
	saved, err := s.Run("run", true)
	leaseOK(t, err)
	for sid, raw := range leaseObject(saved["slices"]) {
		if leaseObject(raw)["reported"] != (sid == "three") {
			t.Fatalf("wrong retired flag %s %v", sid, raw)
		}
	}
	leaseCode(t, retireReceipts(scope, "absent", nil), "RUN_NOT_FOUND")
	graph, err := scope.InstanceJJLock("instance")
	leaseOK(t, err)
	defer graph()
	leaseCode(t, retireReceipts(scope, "run", nil), "LOCK_ORDER_VIOLATION")
	leaseCode(t, markPoolLost(scope, run, nil, "pool", "origin"), "LOCK_ORDER_VIOLATION")
}

func TestOCCRecoveryErrors(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	leaseOK(t, os.Symlink(s.Common, s.Root))
	leaseCode(t, PoolLost(s, "pool", "origin"), "BAD_STATE_PATH")
	s = NewState(t.TempDir(), "workspace")
	root, err := s.Subdir(vocab.RunLocksSubdir, true)
	leaseOK(t, err)
	leaseOK(t, os.WriteFile(root+"/run.json", []byte("{"), 0600))
	leaseCode(t, PoolLost(s, "pool", "origin"), "BAD_STATE_RECORD")
	leaseCode(t, RetireReportedAbsorbed(s.Locks(), "target", "inst", ""), "BAD_STATE_RECORD")
}
