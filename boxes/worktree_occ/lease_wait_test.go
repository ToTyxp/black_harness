package worktree_occ

import (
	"encoding/json"
	"math"
	"os"
	"reflect"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCWaitAny(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	f, err := ReadJSON("../../tests/fixtures/occwait.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 3 {
		t.Fatal("missing wait data")
	}
	w := leaseWait{state: s, target: "refs/heads/feat/topic", wanted: []string{"L"}}
	for _, raw := range cases {
		c := leaseObject(raw)
		run := leaseObject(c["run"])
		leaseOK(t, s.SaveRun(run))
		_, row := abortItem(run)
		lease, err := Projected(row)
		leaseOK(t, err)
		got, err := w.observe(lease, true)
		leaseOK(t, err)
		a, err := json.Marshal(got)
		leaseOK(t, err)
		b, err := json.Marshal(c["result"])
		leaseOK(t, err)
		if string(a) != string(b) {
			t.Fatalf("got %s want %s", a, b)
		}
	}
}

func TestOCCWaitPolling(t *testing.T) {
	e, repo, s, options := submitExample(t)
	zero := 0.0
	wait := worktree.WaitAnyOptions{Branch: "topic", TimeoutSec: &zero}
	empty, err := e.WaitAny(repo, wait)
	if err != nil || !reflect.DeepEqual(empty, map[string]any{"ok": true, "timed_out": false, "pending": []string{}}) {
		t.Fatal(empty, err)
	}
	receipt, err := e.Submit(repo, options)
	leaseOK(t, err)
	id := receipt.Tickets[0].LeaseID
	wait.LeaseIDs = []string{id}
	out, err := e.WaitAny(repo, wait)
	if err != nil || !reflect.DeepEqual(out, map[string]any{"ok": true, "timed_out": true, "pending": []string{id}}) {
		t.Fatal(out, err)
	}
	w := leaseWait{state: s, repo: repo, target: "refs/heads/feat/topic", wanted: []string{id}}
	if got, err := w.poll(time.Now(), 60); got != nil || err != nil {
		t.Fatal(got, err)
	}
	wait.LeaseIDs = []string{"missing"}
	_, err = e.WaitAny(repo, wait)
	leaseCode(t, err, "LEASE_NOT_FOUND")
	for _, bad := range []float64{-1, math.NaN(), math.Inf(1)} {
		wait.TimeoutSec = &bad
		_, err = e.WaitAny(repo, wait)
		leaseCode(t, err, "BAD_WAIT_TIMEOUT")
	}
	wait.Branch = "../bad"
	if _, err := e.WaitAny(repo, wait); err == nil {
		t.Fatal("invalid branch")
	}
	if _, err := e.WaitAny(repo+"/missing", wait); err == nil {
		t.Fatal("missing repo")
	}
	leaseOK(t, w.recover("run"))
	run, err := s.Run("run", true)
	leaseOK(t, err)
	item, row := abortItem(run)
	lease, err := Projected(row)
	leaseOK(t, err)
	if current, err := w.observe(lease, false); err != nil || current != nil {
		t.Fatal(current, err)
	}
	lock, err := s.Locks().SliceLock("run", "one", false)
	leaseOK(t, err)
	_, err = w.observe(lease, false)
	leaseCode(t, err, "SLICE_LOCK_BUSY")
	lock()
	wrong := lease
	wrong.LeaseID = "other"
	if _, err := w.observe(wrong, false); err == nil {
		t.Fatal("wrong lease")
	}
	wrong = lease
	wrong.InstanceID = "other"
	_, err = w.observe(wrong, false)
	leaseCode(t, err, "BRANCH_INSTANCE_MISMATCH")
	row["state"] = "SUBMITTED"
	leaseOK(t, s.SaveRun(run))
	if current, err := w.observe(lease, false); err != nil || current != nil {
		t.Fatal(current, err)
	}
	// A submitted lease without a pinned candidate cannot be absorbed.
	if _, err := w.poll(time.Now(), 0); err == nil {
		t.Fatal("missing candidate accepted")
	}
	row["state"] = "UNKNOWN"
	row["detail"] = "waiting"
	leaseOK(t, s.SaveRun(run))
	out, err = w.poll(time.Now(), 0)
	if err != nil || out["state"] != "UNKNOWN" {
		t.Fatal(out, err)
	}
	row["state"] = "ESCALATED"
	item["reported"] = true
	leaseOK(t, s.SaveRun(run))
	w.wanted = nil
	if got, err := w.observe(lease, false); err != nil || got != nil {
		t.Fatal("duplicate claim", got, err)
	}
	item["reported"] = false
	run["partial_landed"] = map[string]any{"lease_id": id, "first_failure": "interrupted"}
	leaseOK(t, s.SaveRun(run))
	if got, _ := w.poll(time.Now(), 0); got != nil {
		t.Fatal("journal not first", got)
	}
}

func TestOCCWaitStorageFailures(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	w := leaseWait{state: s, target: "refs/heads/feat/topic"}
	if err := w.recover("missing"); err == nil {
		t.Fatal("missing run")
	}
	path, err := s.Subdir(vocab.LocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Rename(path, path+".old"))
	leaseOK(t, os.Symlink(s.Common, path))
	if err := w.recover("run"); err == nil {
		t.Fatal("invalid run lock")
	}
	s = NewState(t.TempDir(), "workspace")
	w.state = s
	leaseOK(t, os.Symlink(s.Common, s.Root))
	if err := w.recover("run"); err == nil {
		t.Fatal("invalid policy lock")
	}
	if _, _, _, err := w.selection(); err == nil {
		t.Fatal("invalid state")
	}
	w.target = "refs/heads/feat/topic--dep-x"
	if _, _, _, err := w.selection(); err == nil {
		t.Fatal("invalid child")
	}
	w.target = "refs/heads/feat/topic"
	s = NewState(t.TempDir(), "workspace")
	w.state = s
	leaseOK(t, os.Mkdir(s.Root, 0700))
	leaseOK(t, os.Symlink(s.Common, s.Root+"/"+vocab.RunLocksSubdir))
	if _, _, _, err := w.selection(); err == nil {
		t.Fatal("invalid runs")
	}
}

func TestOCCWaitDelegation(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	id := "inst_dep_demo"
	key := DelegationID(id)
	lease := worktree.DelegationLease{DelegationID: key, ParentBranch: "feat/task", ParentInstanceID: "p", ParentContractVersion: 1,
		ChildBranch: "feat/task--dep-x", ChildInstanceID: id, BaseSHA: "abc", Generation: 1, State: worktree.DelegationActive,
		WriteScope: []string{"src/**"}, Protect: []string{}, ReadPins: []worktree.ReadPin{}, DirtyPaths: []string{}}
	leaseOK(t, SaveDelegation(s, lease))
	child := "refs/heads/feat/task--dep-x"
	branch, err := InstancePath(s, child, true)
	leaseOK(t, err)
	leaseOK(t, WriteJSON(branch, map[string]any{"instance_id": id, "target_ref": child, "contract": map[string]any{"base_ref": "refs/heads/feat/task"}}))
	w := leaseWait{state: s, target: child}
	_, delegated, found, err := w.selection()
	if err != nil || !delegated || len(found) != 0 {
		t.Fatalf("delegate: %v %#v", delegated, err)
	}
}

func TestOCCWaitCorruptStates(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	f, err := ReadJSON("../../tests/fixtures/occwait.json")
	leaseOK(t, err)
	run := leaseObject(leaseObject(leaseList(f["cases"])[0])["run"])
	leaseOK(t, s.SaveRun(run))
	w := leaseWait{state: s, target: leaseText(run["target_ref"])}
	path, err := InstancePath(s, w.target, true)
	leaseOK(t, err)
	leaseOK(t, os.WriteFile(path, []byte("{"), 0600))
	_, err = w.observe(worktree.ScopeLease{RunID: "run", SliceID: "one", LeaseID: "L"}, false)
	leaseCode(t, err, "BAD_STATE_RECORD")
	leaseOK(t, WriteJSON(path, map[string]any{"instance_id": "I", "target_ref": w.target, "contract": map[string]any{"base_ref": "refs/heads/main"}}))
	run["request"] = map[string]any{}
	leaseOK(t, s.SaveRun(run))
	_, _, _, err = w.selection()
	leaseCode(t, err, "LEASE_MISMATCH")
}
