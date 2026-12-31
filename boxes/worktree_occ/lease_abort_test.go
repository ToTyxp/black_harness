package worktree_occ

import (
	"os"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func abortItem(run map[string]any) (map[string]any, map[string]any) {
	item := leaseObject(leaseObject(run["slices"])["one"])
	return item, leaseObject(item["lease"])
}

func TestOCCAbortReverify(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	f, err := ReadJSON("../../tests/fixtures/occabort.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 4 {
		t.Fatal("missing reverify scenarios")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		run := leaseObject(c["run"])
		item, row := abortItem(run)
		got, req, err := fenceAbort(s, run, item, row, "stop", false)
		if req != nil {
			t.Fatal("local verifier should not stop a remote worker")
		}
		if code := leaseText(c["error"]); code != "" {
			if e := leaseCode(t, err, code); e.Message != c["message"] {
				t.Fatal(e)
			}
			continue
		}
		leaseOK(t, err)
		if got["state"] != c["state"] || got["ok"] != c["ok"] || got["detail"] != c["detail"] {
			t.Fatal(got, c)
		}
	}
}

func TestOCCAbortConfirmation(t *testing.T) {
	e, repo, s, _ := dispatchExample(t)
	opts := worktree.AbortLeaseOptions{Branch: "topic", LeaseID: "L", Reason: "requested"}
	result, err := e.AbortLease(repo, opts)
	if err != nil || result["ok"] != false || result["state"] != "UNKNOWN" {
		t.Fatalf("unsafe abort %v %#v", result, err)
	}
	opts.ConfirmStopped = func(binding map[string]any) (runner.StopConfirmation, error) {
		if binding["lease_id"] != "L" || binding["attempt_id"] != "A" {
			t.Fatal(binding)
		}
		unlock, err := s.Locks().SliceLock("run", "one", false)
		leaseOK(t, err)
		defer unlock()
		r, err := s.Run("run", true)
		leaseOK(t, err)
		_, row := abortItem(r)
		if row["state"] != "UNKNOWN" {
			t.Fatal("pool contacted before fence")
		}
		return runner.StopConfirmation{Confirmed: true, Reason: "stopped"}, nil
	}
	result, err = e.AbortLease(repo, opts)
	if err != nil || result["ok"] != true || result["state"] != "ABORTED" {
		t.Fatal(result, err)
	}
	result, err = e.AbortLease(repo, opts)
	if err != nil || result["ok"] != true {
		t.Fatal(result, err)
	}
}

func TestOCCAbortMovedDuringConfirmation(t *testing.T) {
	e, repo, s, _ := dispatchExample(t)
	opts := worktree.AbortLeaseOptions{Branch: "topic", LeaseID: "L", Reason: "requested"}
	opts.ConfirmStopped = func(map[string]any) (runner.StopConfirmation, error) {
		r, err := s.Run("run", true)
		leaseOK(t, err)
		_, row := abortItem(r)
		row["detail"] = "changed"
		leaseOK(t, s.SaveRun(r))
		return runner.StopConfirmation{Confirmed: true, Reason: "stopped"}, nil
	}
	_, err := e.AbortLease(repo, opts)
	leaseCode(t, err, "LEASE_MISMATCH")
	opts.ConfirmStopped = func(map[string]any) (runner.StopConfirmation, error) {
		return runner.StopConfirmation{Confirmed: true, Reason: "not_started"}, nil
	}
	got, err := e.AbortLease(repo, opts)
	if err != nil || got["ok"] != false || got["state"] != "UNKNOWN" {
		t.Fatal(got, err)
	}
	for _, pair := range [][2]string{{repo + "/missing", "topic"}, {repo, "../bad"}, {repo, "other"}} {
		opts.Branch = pair[1]
		if _, err := e.AbortLease(pair[0], opts); err == nil {
			t.Fatal("invalid abort", pair)
		}
	}
}

func TestOCCAbortBoundaryErrors(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	opts := worktree.AbortLeaseOptions{LeaseID: "wrong"}
	call := func() {
		t.Helper()
		if _, _, err := beginAbort(s.Common, s, "run", "one", opts); err == nil {
			t.Fatal("abort admitted")
		}
	}
	call()
	if _, err := completeAbort(s, "run", "one", opts, nil, runner.StopConfirmation{}); err == nil {
		t.Fatal("confirmed missing run")
	}
	f, err := ReadJSON("../../tests/fixtures/occabort.json")
	leaseOK(t, err)
	run := leaseObject(leaseObject(leaseList(f["cases"])[0])["run"])
	leaseOK(t, s.SaveRun(run))
	call()
	unlock, err := s.Locks().SliceLock("run", "one", false)
	leaseOK(t, err)
	if _, err := completeAbort(s, "run", "one", opts, nil, runner.StopConfirmation{}); err == nil {
		t.Fatal("confirmed busy slice")
	}
	unlock()
	sid := "one"
	lock, err := s.LockPath("run", &sid, false)
	leaseOK(t, err)
	leaseOK(t, os.Rename(lock, lock+".old"))
	leaseOK(t, os.Symlink(lock+".old", lock))
	call()
	locks, err := s.Subdir(vocab.LocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Rename(locks, locks+".old"))
	leaseOK(t, os.Symlink(s.Common, locks))
	call()
	s = NewState(s.Common+"/missing", "workspace")
	call()
	item, row := abortItem(run)
	attempt := Latest(item)
	if _, err := abortReverify(s, run, row, attempt, "stop"); err == nil {
		t.Fatal("reverify save")
	}
	if _, err := finishAbort(s, run, item, row, "stop"); err == nil {
		t.Fatal("abort save")
	}
	row["state"] = "ACTIVE"
	attempt["dispatch_kind"] = "worker"
	row["pool_instance_id"] = "P"
	if _, _, err := fenceAbort(s, run, item, row, "stop", false); err == nil {
		t.Fatal("fence save")
	}
}

func TestOCCAbortStates(t *testing.T) {
	_, _, s, run := dispatchExample(t)
	item, row := abortItem(run)
	row["state"] = "SUBMITTED"
	out, _, err := fenceAbort(s, run, item, row, "abort", false)
	if err != nil || out["ok"] != true || out["state"] != "ABORTED" {
		t.Fatal(out, err)
	}
	row["state"] = "ACTIVE"
	leaseObject(Latest(item)["budget"])["attempt_id"] = ""
	if _, _, err := fenceAbort(s, run, item, row, "stop", false); err == nil {
		t.Fatal("invalid authorization")
	}
	row["extra"] = true
	if _, _, err := fenceAbort(s, run, item, row, "stop", true); err == nil {
		t.Fatal("malformed settlement")
	}
	delete(row, "extra")
	if _, _, err := fenceAbort(s, run, item, row, "stop", true); err != nil {
		t.Fatalf("settled receipt: %#v", err)
	}
	row["pool_instance_id"] = "P"
	leaseOK(t, s.SaveRun(run))
	current, err := s.Run("run", true)
	leaseOK(t, err)
	_, currentRow := abortItem(current)
	other := "different"
	_, err = completeAbort(s, "run", "one", worktree.AbortLeaseOptions{LeaseID: "L"}, &stopRequest{row: currentRow}, runner.StopConfirmation{PoolInstanceID: &other})
	leaseCode(t, err, "POOL_BINDING_MISMATCH")
}
