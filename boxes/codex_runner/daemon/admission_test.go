package daemon

import (
	"encoding/json"
	"math"
	"os"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
)

func granted(item *slot) bool {
	select {
	case <-item.ready:
		return true
	default:
		return false
	}
}

func TestAdmissionContract(t *testing.T) {
	var f struct {
		Cases []struct {
			Max           int `json:"max_active_turns"`
			WorkerLimit   int `json:"max_active_worker_turns"`
			Workers       []bool
			Grants        [][]bool
			Release       []int
			ActiveWorkers int `json:"active_worker_turns"`
			ActiveReaders int `json:"active_read_turns"`
			QueuedWorkers int `json:"queued_worker_turns"`
			QueuedReaders int `json:"queued_read_turns"`
		}
		Wait    []float64 `json:"wait_ms"`
		Expired []bool    `json:"deadline_expired"`
	}
	raw, err := os.ReadFile("../../../tests/fixtures/admission.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	now := time.Unix(10, 333333000)
	for _, c := range f.Cases {
		limits := modelpolicy.GetPoolPolicy()
		limits.MaxActiveTurns, limits.MaxActiveWorkerTurns = c.Max, c.WorkerLimit
		a := newAdmission(limits)
		var slots []*slot
		for _, worker := range c.Workers {
			slots = append(slots, a.queue(worker, time.Unix(8, 0)))
		}
		for i, expected := range c.Grants {
			if i > 0 {
				a.release(slots[c.Release[i-1]])
			}
			a.admit(now, nil, false)
			for j, want := range expected {
				if granted(slots[j]) != want {
					t.Fatalf("step %d slot %d want granted=%v", i, j, want)
				}
			}
			if i == 0 {
				s := a.status(now, nil)
				if s["active_worker_turns"] != c.ActiveWorkers || s["active_read_turns"] != c.ActiveReaders || s["queued_worker_turns"] != c.QueuedWorkers || s["queued_read_turns"] != c.QueuedReaders {
					t.Fatal(s)
				}
			}
		}
		if slots[0].waitMS != f.Wait[0] || slots[0].elapsed(time.Unix(7, 0)) != f.Wait[1] {
			t.Fatal(slots[0])
		}
	}
	deadline := 10.0
	budget := &runner.BudgetEnvelope{DeadlineTS: &deadline}
	if budgetDeadlineExpired(budget, time.Unix(10, 0)) != f.Expired[0] || budgetDeadlineExpired(budget, time.Unix(9, 0)) != f.Expired[1] {
		t.Fatal("deadline boundary")
	}
	deadline = math.NaN()
	if !budgetDeadlineExpired(budget, now) || budgetDeadlineExpired(nil, now) || budgetDeadlineExpired(&runner.BudgetEnvelope{}, now) {
		t.Fatal("optional deadline")
	}
}

func TestPoolPressure(t *testing.T) {
	limits := modelpolicy.GetPoolPolicy()
	limits.MaxActiveTurns, limits.MaxActiveWorkerTurns, limits.SoftMaxRSSMB = 3, 2, 1
	a := newAdmission(limits)
	now := time.Now()
	first := a.queue(true, now)
	high := 1024 * 1024
	if a.backpressure(&high) {
		t.Fatal("empty pool cannot block")
	}
	a.admit(now, &high, true)
	if granted(first) {
		t.Fatal("closed reader admitted work")
	}
	a.admit(now, &high, false)
	second := a.queue(true, now)
	read := a.queue(false, now)
	a.admit(now, &high, false)
	if !granted(first) || granted(second) || !granted(read) {
		t.Fatal("worker pressure leaked into read quota")
	}
	status := a.status(now.Add(time.Second), &high)
	if status["rss_backpressure"] != true || status["oldest_worker_queue_ms"] != 1000.0 {
		t.Fatal(status)
	}
	if _, err := protocol.Encode(status); err != nil {
		t.Fatal(err)
	}
	low := high - 1
	a.admit(now, &low, false)
	if !granted(second) {
		t.Fatal("worker did not resume")
	}
	extra := a.queue(true, now)
	a.release(extra)
	if len(a.waiting) != 0 || granted(extra) {
		t.Fatal("withdrawal failed")
	}
}

func TestResidentSet(t *testing.T) {
	if rss := poolRSS(os.Getpid(), os.Getpid()); rss == nil || *rss <= 0 {
		t.Fatal("current resident bytes unavailable")
	}
	if rss := poolRSS(os.Getpid(), os.Getppid()); rss == nil || *rss <= 0 {
		t.Fatal("distinct process not included")
	}
	if poolRSS(os.Getpid(), 1<<31-1) != nil || residentBytes(-1) != nil {
		t.Fatal("invalid RSS sample counted")
	}
}
