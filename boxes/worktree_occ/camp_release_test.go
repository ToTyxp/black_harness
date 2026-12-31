package worktree_occ

import (
	"os"
	"testing"
)

func TestOCCCampRelease(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occcamprelease.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 6 {
		t.Fatal("missing camp cases")
	}
	s := NewState(t.TempDir(), "workspace")
	for _, raw := range cases {
		c := leaseObject(raw)
		item := leaseObject(c["item"])
		lease := leaseObject(item["lease"])
		if lease["job_pid"] == nil {
			lease["job_pid"] = os.Getpid()
		}
		run := map[string]any{"run_id": "run", "instance_id": "I", "target_ref": "refs/heads/topic", "slices": map[string]any{"one": item}}
		leaseOK(t, s.SaveRun(run))
		leaseOK(t, releaseJob(s, "run", "one", leaseText(c["lease"]), "error"))
		got, err := s.Run("run", true)
		leaseOK(t, err)
		current := leaseObject(leaseObject(got["slices"])["one"])
		row := leaseObject(current["lease"])
		if current["host_released"] != c["released"] || row["state"] != c["state"] || row["detail"] != c["detail"] {
			t.Fatalf("%s: got %+v", c["mode"], current)
		}
	}
	leaseCode(t, releaseJob(s, "gone", "one", "L", "error"), "RUN_NOT_FOUND")
	release, err := s.Locks().SliceLock("run", "one", false)
	leaseOK(t, err)
	defer release()
	leaseCode(t, releaseJob(s, "run", "one", "L", "error"), "SLICE_LOCK_BUSY")
}
