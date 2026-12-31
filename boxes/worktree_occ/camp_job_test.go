package worktree_occ

import (
	"errors"
	"os"
	"testing"
	"time"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCRunJob(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occrunjob.json")
	leaseOK(t, err)
	e, repo, s, opts := submitExample(t)
	cases := leaseList(fixture["cases"])
	if len(cases) != 4 {
		t.Fatal("invalid job fixtures")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		_, err := e.RunJob(repo, leaseText(c["id"]), c["generation"].(int))
		if failure := leaseCode(t, err, leaseText(c["error"])); failure.Phase != c["phase"] || failure.Message != c["message"] {
			t.Fatal(failure)
		}
	}
	if _, err := e.RunJob(repo+"/missing", "valid", 1); err == nil {
		t.Fatal("unknown repo")
	}
	_, err = e.RunJob(repo, "absent", 1)
	leaseCode(t, err, "LEASE_NOT_FOUND")
	receipt, err := e.Submit(repo, opts)
	leaseOK(t, err)
	ticket := receipt.Tickets[0]
	run, err := s.Run(ticket.RunID, true)
	leaseOK(t, err)
	item, row := abortItem(run)
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation+1)
	leaseCode(t, err, "LEASE_MISMATCH")
	unlock, err := s.Locks().SliceLock(ticket.RunID, ticket.SliceID, false)
	leaseOK(t, err)
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	leaseCode(t, err, "SLICE_LOCK_BUSY")
	unlock()
	row["generation"] = ticket.Generation + 1
	leaseOK(t, s.SaveRun(run))
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	leaseCode(t, err, "LEASE_MISMATCH")
	row["generation"] = ticket.Generation
	item["reserved_effort"] = "high"
	leaseOK(t, s.SaveRun(run))
	dir, err := s.Subdir(vocab.RunLocksSubdir, false)
	leaseOK(t, err)
	leaseOK(t, os.Chmod(dir, 0555))
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	leaseOK(t, os.Chmod(dir, 0700))
	if err == nil {
		t.Fatal("failed claim accepted")
	}
	// Use an explicit deterministic worker. The test only claims and
	// interrupts a ticket; it never starts a model or a host.
	e.Rounds = NewSliceRounds(func(runner.TurnRequest) (runner.TurnResult, error) {
		return runner.TurnResult{}, vocab.NewError("test", "FIXED_INTERRUPTION", "controlled")
	}, nil, nil, e.ConfigDir, nil)
	result, runErr := e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	if runErr != nil || leaseObject(result["turn"])["reason"] != "FIXED_INTERRUPTION" || leaseObject(result["failure"])["code"] != "RESULT_UNKNOWN" {
		t.Fatalf("missing uncertain launch result %#v, %v", result, runErr)
	}
	saved, err := s.Run(ticket.RunID, true)
	leaseOK(t, err)
	claimed, owned := abortItem(saved)
	if claimed["claimed"] != true || claimed["host_released"] != true || owned["job_pid"] != os.Getpid() || owned["state"] != "UNKNOWN" {
		t.Fatal("job not released", claimed)
	}
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	leaseCode(t, err, "LEASE_MISMATCH")
}

func TestOCCJobEvents(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run, _ := handoffExample(t)
	item, row := abortItem(run)
	row["job_pid"] = os.Getpid()
	leaseOK(t, s.SaveRun(run))
	leaseObject(item["reservation"])["max_attempts"] = 1
	job, err := freezeJob("repo", s, run, item)
	leaseOK(t, err)
	failed := func(RoundRequest) (map[string]any, error) { return nil, vocab.NewError("dispatch", "FAILED", "reason") }
	finishCount := 0
	events := &worktree.WorkerEvents{Finish: func(repo string, result runner.TurnResult, started float64, key *string) (string, error) {
		if repo != "repo" || result.Reason != "FAILED" || result.Phase != "turn" || result.ExitCode != 1 || result.OK || started <= 0 || key == nil || *key != "A" {
			t.Fatal("wrong finish evidence", result, key)
		}
		finishCount++
		return "event", nil
	}}
	_, err = job.execute(failed, events)
	leaseCode(t, err, "FAILED")
	if finishCount != 1 {
		t.Fatal("missing finish")
	}
	item["rounds"] = []any{map[string]any{"lease_id": "L", "attempt_states": map[string]any{"A": "authorized"}, "budget": map[string]any{"attempt_id": "A"}}}
	leaseOK(t, s.SaveRun(run))
	_, err = job.execute(failed, events)
	leaseCode(t, err, "FAILED")
	if finishCount != 2 {
		t.Fatal("latest authorization not reported")
	}
	leaseObject(Latest(item)["budget"])["attempt_id"] = ""
	leaseOK(t, s.SaveRun(run))
	if _, err = job.execute(failed, events); err == nil || finishCount != 2 {
		t.Fatal("invalid identity accepted")
	}
	job.inline = true
	_, err = job.execute(failed, events)
	leaseCode(t, err, "FAILED")
	if finishCount != 2 {
		t.Fatal("inline event")
	}
	observed := false
	success := func(r RoundRequest) (map[string]any, error) {
		return map[string]any{"lease_id": *r.LeaseID, "ok": true}, nil
	}
	events.Audit = func(repo string, result map[string]any) error { observed = result["ok"] == true; return nil }
	if result, err := job.execute(success, events); err != nil || !observed || result["ok"] != true {
		t.Fatal(result, err)
	}
	auditError := errors.New("audit")
	events.Audit = func(string, map[string]any) error { return auditError }
	if _, err = job.execute(success, events); !errors.Is(err, auditError) {
		t.Fatal(err)
	}
	job.request.RunID = "missing"
	job.inline = false
	leaseCode(t, job.finishFailure(events, time.Now(), "FAILED"), "RUN_NOT_FOUND")
	if result, err := job.execute(success, nil); result != nil || err == nil {
		t.Fatal("missing release error")
	}
}

func TestOCCBlankLeaseIdentifiers(t *testing.T) {
	e := &WorktreeOccEngine{}
	for r := rune(0x1c); r <= 0x1f; r++ {
		id := " \t" + string(r) + "\u3000"
		_, err := e.RunJob("", id, 1)
		leaseCode(t, err, "LEASE_MISMATCH")
		_, err = submitFingerprint("refs/heads/feat/test", worktree.SubmitOptions{RequestID: id})
		leaseCode(t, err, "BAD_REQUEST_ID")
		if blankLeaseField(id + "X") {
			t.Errorf("nonempty ID rejected at %U", r)
		}
	}
}

// A malformed stored limit must not turn into a zero-attempt claim.
func TestOCCInvalidJobReservation(t *testing.T) {
	e, repo, s, options := submitExample(t)
	receipt, err := e.Submit(repo, options)
	leaseOK(t, err)
	run, err := s.Run(receipt.RunID, true)
	leaseOK(t, err)
	item, _ := abortItem(run)
	budget := leaseObject(item["reservation"])
	budget["max_attempts"] = "2"
	leaseOK(t, s.SaveRun(run))
	ticket := receipt.Tickets[0]
	_, err = e.RunJob(repo, ticket.LeaseID, ticket.Generation)
	leaseCode(t, err, "BAD_STATE_RECORD")
	after, err := s.Run(receipt.RunID, true)
	leaseOK(t, err)
	unchanged, _ := abortItem(after)
	if unchanged["claimed"] == true {
		t.Fatal("invalid ticket claimed")
	}
	pid := os.Getpid()
	leaseOK(t, e.HandoffCamp(repo, receipt, &pid, nil))
	leaseCode(t, e.RunCamp(repo, receipt), "BAD_STATE_RECORD")
}
