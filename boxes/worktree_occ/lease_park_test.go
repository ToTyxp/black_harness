package worktree_occ

import (
	"os"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCParkLost(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	f, err := ReadJSON("../../tests/fixtures/occpark.json")
	leaseOK(t, err)
	run := leaseObject(f["run"])
	leaseOK(t, s.SaveRun(run))
	row := worktree.ScopeLease{RunID: "run", SliceID: "a", LeaseID: "a"}
	release, err := s.Locks().SliceLock("run", "b", false)
	leaseOK(t, err)
	_, err = parkLost(s, row)
	leaseCode(t, err, "SLICE_LOCK_BUSY")
	release()
	current, err := parkLost(s, row)
	leaseOK(t, err)
	if current.State != "UNKNOWN" || current.Detail != "JOB_HOST_LOST" {
		t.Fatal(current)
	}
	_, err = parkLost(s, row)
	leaseOK(t, err)
	saved, err := s.Run("run", true)
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 4 {
		t.Fatal("missing lost worker fixtures")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		item := leaseObject(leaseObject(saved["slices"])[leaseText(c["id"])])
		lease := leaseObject(item["lease"])
		if lease["state"] != c["state"] || leaseText(lease["detail"]) != c["detail"] {
			t.Errorf("wrong peer %v %v", c, lease)
		}
	}
	leaseOK(t, s.SaveRun(run))
	dir, err := s.Subdir(vocab.RunLocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Chmod(dir, 0555))
	_, err = parkLost(s, row)
	leaseOK(t, os.Chmod(dir, 0700))
	if err == nil {
		t.Fatal("lost save error")
	}
}

func TestOCCLostLockFailures(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	row := worktree.ScopeLease{RunID: "run", SliceID: "a", LeaseID: "a"}
	if _, err := parkLost(s, row); err == nil {
		t.Fatal("missing run accepted")
	}
	locks, err := s.Subdir(vocab.LocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Rename(locks, locks+".old"))
	leaseOK(t, os.Symlink(s.Common, locks))
	if _, err := parkLost(s, row); err == nil {
		t.Fatal("bad lock path accepted")
	}
	s = NewState(s.Common+"/absent", "workspace")
	if _, err := parkLost(s, row); err == nil {
		t.Fatal("bad policy path accepted")
	}
}

func TestOCCClaimReceipt(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	f, err := ReadJSON("../../tests/fixtures/occpending.json")
	leaseOK(t, err)
	run := leaseObject(f["run"])
	candidates := map[string]bool{"two": true, "three": true}
	got, err := claimReceipt(s, run, nil, candidates, true)
	if err != nil || got == nil || got.LeaseID != "three" {
		t.Fatal(got, err)
	}
	if again, err := claimReceipt(s, run, nil, candidates, true); again != nil || err != nil {
		t.Fatal("duplicate delivery", again, err)
	}
	got, err = claimReceipt(s, run, []string{"three"}, candidates, false)
	if err != nil || got == nil || got.LeaseID != "three" {
		t.Fatal(got, err)
	}
	item := leaseObject(leaseObject(run["slices"])["three"])
	item["reported"] = false
	if _, err := claimReceipt(NewState(s.Common+"/absent", ""), run, nil, candidates, true); err == nil {
		t.Fatal("missing claim save")
	}
	leaseObject(item["lease"])["generation"] = "bad"
	if _, err := claimReceipt(s, run, []string{"three"}, candidates, false); err == nil {
		t.Fatal("bad receipt")
	}
}
