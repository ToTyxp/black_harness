package worktree_occ

import (
	"errors"
	"fmt"
	"os"
	"sync/atomic"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCRunCamp(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occruncamp.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 2 {
		t.Fatal("missing start rejections")
	}
	e, repo, s, opts := submitExample(t)
	_, sample := handoffExample(t)
	for _, raw := range cases {
		c := leaseObject(raw)
		sample.Replayed = c["replay"] == true
		err := e.RunCamp(repo, sample)
		if failure := leaseCode(t, err, leaseText(c["error"])); failure.Message != c["message"] || failure.Phase != c["phase"] {
			t.Fatal(failure)
		}
	}
	if err := e.RunCamp(repo+"/absent", sample); err == nil {
		t.Fatal("missing repository accepted")
	}
	opts.Slices = append(opts.Slices, map[string]any{"slice_id": "two", "intent": "Write two", "scope": map[string]any{"allowed": []any{"src/two.txt"}}, "verify_cmd": "go test ./..."})
	receipt, err := e.Submit(repo, opts)
	leaseOK(t, err)
	if len(receipt.Tickets) != 2 {
		t.Fatal(receipt)
	}
	pid := os.Getpid()
	leaseOK(t, e.HandoffCamp(repo, receipt, &pid, nil))
	var calls atomic.Int32
	e.Rounds = NewSliceRounds(func(runner.TurnRequest) (runner.TurnResult, error) {
		calls.Add(1)
		return runner.TurnResult{}, vocab.NewError("test", "CONTROLLED", "worker interrupted")
	}, nil, nil, e.ConfigDir, nil)
	leaseOK(t, e.RunCamp(repo, receipt))
	run, err := s.Run(receipt.RunID, true)
	leaseOK(t, err)
	if calls.Load() != 2 || run["camp_started"] != true {
		t.Fatal("incomplete dispatch", calls.Load())
	}
	for _, id := range []string{"one", "two"} {
		item := leaseObject(leaseObject(run["slices"])[id])
		if item["host_released"] != true || leaseObject(item["lease"])["state"] != "UNKNOWN" {
			t.Fatalf("unsettled %s: %+v", id, item)
		}
	}
	leaseCode(t, e.RunCamp(repo, receipt), "LEASE_MISMATCH")
	if calls.Load() != 2 {
		t.Fatal("replayed dispatch")
	}
}

func TestOCCCampConcurrency(t *testing.T) {
	limit := worktree.F3MaxParallelSlots
	jobs := make([]campJob, limit+2)
	for i := range jobs {
		jobs[i].attemptID = fmt.Sprint(i)
	}
	var calls, live, maximum atomic.Int32
	arrived := make(chan struct{})
	sentinel := errors.New("first completed failure")
	err := runCampJobs(jobs, func(job campJob) error {
		n := live.Add(1)
		defer live.Add(-1)
		sequence := calls.Add(1)
		for prev := maximum.Load(); prev < n && !maximum.CompareAndSwap(prev, n); prev = maximum.Load() {
		}
		if sequence == int32(limit) {
			close(arrived)
		}
		<-arrived
		if job.attemptID == "0" {
			return sentinel
		}
		return nil
	})
	if !errors.Is(err, sentinel) || live.Load() != 0 || calls.Load() != int32(len(jobs)) || maximum.Load() != int32(limit) {
		t.Fatalf("lost completion: %v, live %d, total %d, peak %d", err, live.Load(), calls.Load(), maximum.Load())
	}
	if err := runCampJobs(nil, func(campJob) error { return sentinel }); err != nil {
		t.Fatal(err)
	}
}
