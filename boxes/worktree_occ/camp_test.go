package worktree_occ

import (
	"os"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func handoffExample(t *testing.T) (map[string]any, worktree.SubmitResult) {
	t.Helper()
	f, err := ReadJSON("../../tests/fixtures/occhandoff.json")
	leaseOK(t, err)
	run := leaseObject(leaseObject(leaseList(f["cases"])[0])["run"])
	target := "refs/heads/feat/topic"
	run["target_ref"] = target
	run["instance_id"] = "inst_live"
	item := leaseObject(leaseObject(run["slices"])["one"])
	row := leaseObject(item["lease"])
	ticket := leaseObject(leaseList(leaseObject(leaseObject(run["request"])["receipt"])["tickets"])[0])
	ticket["branch"], row["branch"] = vocab.ShortBranchName(target), vocab.ShortBranchName(target)
	ticket["instance_id"], row["instance_id"] = "inst_live", "inst_live"
	leaseObject(ticket["binding"])["instance_id"] = "inst_live"
	receipt, err := replayReceipt(run, "R")
	leaseOK(t, err)
	receipt.Replayed = false
	return run, receipt
}

func TestOCCCampHandoff(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occhandoff.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 6 {
		t.Fatal("missing host failure fixtures")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		run := leaseObject(c["run"])
		s := NewState(t.TempDir(), "workspace")
		leaseOK(t, s.SaveRun(run))
		receipt, err := replayReceipt(run, "R")
		leaseOK(t, err)
		receipt.Replayed = false
		_, items, err := campTransaction(s, receipt, campAction{failure: hostStartFailed})
		if code := leaseText(c["error"]); code != "" {
			leaseCode(t, err, code)
		} else {
			leaseOK(t, err)
			if len(items) != c["eligible"] {
				t.Fatal("wrong eligibility", items)
			}
		}
		stored, err := s.Run("run", true)
		leaseOK(t, err)
		item := leaseObject(leaseObject(stored["slices"])["one"])
		if item["host_released"] != c["released"] || leaseObject(item["lease"])["state"] != c["state"] {
			t.Fatalf("%v want %+v", item, c)
		}
	}
}

func TestOCCCampStart(t *testing.T) {
	repo, git := delegationRepo(t)
	git("branch", "feat/topic")
	e := &WorktreeOccEngine{ConfigDir: t.TempDir()}
	_, s, err := e.repository(repo)
	leaseOK(t, err)
	run, receipt := handoffExample(t)
	leaseOK(t, s.SaveRun(run))
	pid := os.Getpid()
	if err := e.HandoffCamp(repo, receipt, &pid, nil); err == nil {
		t.Fatal("missing instance accepted")
	}
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "inst_live")
	leaseOK(t, SaveBranchSnapshot(s, b, SaveSnapshotOptions{}))
	leaseOK(t, e.HandoffCamp(repo, receipt, &pid, nil))
	leaseCode(t, e.HandoffCamp(repo, receipt, &pid, nil), "LEASE_MISMATCH")
	active, items, err := campTransaction(s, receipt, campAction{start: true})
	leaseOK(t, err)
	if active["camp_started"] != true || len(items) != 1 || items[0]["claimed"] != true || items[0]["host_released"] != false {
		t.Fatalf("bad start %+v", active)
	}
	_, _, err = campTransaction(s, receipt, campAction{start: true})
	leaseCode(t, err, "LEASE_MISMATCH")
	run["delegation_generation"] = 1
	leaseCode(t, campAdmission(s, run, receipt, campAction{jobPID: pid}), "DELEGATION_NOT_FOUND")
}

func TestOCCCampRejections(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run, r := handoffExample(t)
	fail := campAction{failure: hostStartFailed}
	e := &WorktreeOccEngine{}
	leaseCode(t, e.HandoffCamp("not-a-repo", r, nil, nil), "INVALID_JOB_RECEIPT")
	reason := hostStartFailed
	if err := e.HandoffCamp(s.Common+"/absent", r, nil, &reason); err == nil {
		t.Fatal("missing repository")
	}
	reject := func(s *State, r worktree.SubmitResult) {
		t.Helper()
		if _, _, err := campTransaction(s, r, fail); err == nil {
			t.Fatal("invalid handoff accepted")
		}
	}
	bad := r
	bad.Replayed = true
	reject(s, bad)
	bad.RunID = "../wrong"
	bad.Replayed = false
	reject(s, bad)
	reject(NewState(s.Common+"/missing", "workspace"), r)
	reject(s, r)
	dir, err := s.Subdir(vocab.LocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Rename(dir, dir+".saved"))
	leaseOK(t, os.Symlink(s.Common, dir))
	reject(s, r)
	leaseOK(t, os.Remove(dir))
	leaseOK(t, s.SaveRun(run))
	bad = r
	bad.RequestID = "other"
	reject(s, bad)
	bad = r
	bad.Tickets = nil
	reject(s, bad)
	release, err := s.Locks().SliceLock("run", "one", false)
	leaseOK(t, err)
	reject(s, r)
	release()
	runDir, err := s.Subdir(vocab.RunLocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Chmod(runDir, 0555))
	reject(s, r)
	leaseOK(t, os.Chmod(runDir, 0700))
}

func TestOCCCampTicket(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run, r := handoffExample(t)
	item := leaseObject(leaseObject(run["slices"])["one"])
	row := leaseObject(item["lease"])
	apply := func(a campAction) error {
		_, err := campTicket(s, run, item, r.Tickets[0], a)
		return err
	}
	start := campAction{start: true}
	leaseCode(t, apply(start), "LEASE_MISMATCH")
	row["state"] = "UNKNOWN"
	leaseOK(t, apply(start))
	if item["host_released"] != true {
		t.Fatal("unknown still claimed")
	}
	row["state"] = "ACTIVE"
	row["generation"] = 2
	leaseCode(t, apply(start), "LEASE_MISMATCH")
	row["generation"] = 1
	run["delegation_generation"] = 1
	leaseCode(t, apply(start), "DELEGATION_NOT_FOUND")
	delete(run, "delegation_generation")
	item["rounds"] = []any{map[string]any{"dispatch_kind": "worker", "attempt_states": map[string]any{"A": "started"}}}
	leaseOK(t, apply(campAction{failure: hostStartFailed}))
	if item["attempts_used"] != 1 {
		t.Fatal(item)
	}
}
