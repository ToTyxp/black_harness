// Package daemon owns the Unix-socket pool and the lifetime of its leased turns.
package daemon

import (
	"math"
	"slices"
	"syscall"
	"time"
	"unsafe"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
)

const (
	open     = "OPEN"
	draining = "DRAINING"
	reaping  = "REAPING"
)

// Darwin's PROC_PIDTASKINFO returns two sizes, four clock values and twelve
// 32-bit counters. proc_info is used directly so the daemon stays CGO-free.
func residentBytes(pid int) *int {
	if pid <= 0 {
		return nil
	}
	const procInfoCallPIDInfo, procPIDTaskInfo = 2, 4
	var info struct {
		Virtual, Resident uint64
		Times             [4]uint64
		Counters          [12]int32
	}
	size := unsafe.Sizeof(info)
	read, _, err := syscall.Syscall6(syscall.SYS_PROC_INFO, procInfoCallPIDInfo, uintptr(pid), procPIDTaskInfo, 0, uintptr(unsafe.Pointer(&info)), size)
	if err != 0 || read != size {
		return nil
	}
	result := int(info.Resident)
	return &result
}

func poolRSS(pool, app int) *int {
	total := residentBytes(pool)
	if total != nil && app != 0 && app != pool {
		usage := residentBytes(app)
		if usage == nil {
			return nil
		}
		*total += *usage
	}
	return total
}

func budgetDeadlineExpired(budget *runner.BudgetEnvelope, now time.Time) bool {
	if budget == nil || budget.DeadlineTS == nil {
		return false
	}
	deadline := *budget.DeadlineTS
	return math.IsNaN(deadline) || math.IsInf(deadline, 0) || float64(now.Unix())+float64(now.Nanosecond())/1e9 >= deadline
}

type slot struct {
	worker bool
	since  time.Time
	ready  chan struct{}
	waitMS float64
}

func (s *slot) elapsed(now time.Time) float64 {
	return math.RoundToEven(float64(max(0, now.Sub(s.since)))/1e3) / 1e3
}

// All admission operations run under the pool's ownership lock. A grant is
// counted before waking its client, even if that client is about to cancel.
type admission struct {
	limits   modelpolicy.PoolConcurrencyPolicy
	waiting  []*slot
	slots    map[*slot]bool
	phase    string
	stopping bool
}

func newAdmission(limits modelpolicy.PoolConcurrencyPolicy) admission {
	return admission{limits: limits, slots: map[*slot]bool{}, phase: open}
}

func (a *admission) queue(worker bool, now time.Time) *slot {
	item := &slot{worker: worker, since: now, ready: make(chan struct{})}
	a.waiting = append(a.waiting, item)
	return item
}

func (a *admission) workers() int {
	n := 0
	for _, worker := range a.slots {
		if worker {
			n++
		}
	}
	return n
}

func (a *admission) backpressure(rss *int) bool {
	return len(a.slots) > 0 && rss != nil && *rss >= a.limits.SoftMaxRSSMB*1024*1024
}

func (a *admission) order(workers int) []*slot {
	reserved := a.limits.MaxActiveTurns - a.limits.MaxActiveWorkerTurns
	missing := reserved - (len(a.slots) - workers)
	var priority, remaining []*slot
	for _, s := range a.waiting {
		if !s.worker && len(priority) < missing {
			priority = append(priority, s)
		} else {
			remaining = append(remaining, s)
		}
	}
	return append(priority, remaining...)
}

func (a *admission) admit(now time.Time, rss *int, readerClosed bool) {
	if len(a.waiting) == 0 || a.stopping || a.phase != open || readerClosed || len(a.slots) >= a.limits.MaxActiveTurns {
		return
	}
	workers := a.workers()
	for _, item := range a.order(workers) {
		if len(a.slots) >= a.limits.MaxActiveTurns {
			break
		}
		if item.worker && (workers >= a.limits.MaxActiveWorkerTurns || a.backpressure(rss)) {
			continue
		}
		a.slots[item] = item.worker
		if item.worker {
			workers++
		}
		item.waitMS = item.elapsed(now)
		close(item.ready)
	}
	a.waiting = slices.DeleteFunc(a.waiting, func(item *slot) bool { _, granted := a.slots[item]; return granted })
}

func (a *admission) release(item *slot) {
	delete(a.slots, item)
	a.waiting = slices.DeleteFunc(a.waiting, func(v *slot) bool { return v == item })
}

func (a *admission) status(now time.Time, rss *int) protocol.Message {
	workers, queued := a.workers(), 0
	oldest := map[bool]float64{}
	for _, item := range a.waiting {
		if item.worker {
			queued++
		}
		oldest[item.worker] = max(oldest[item.worker], item.elapsed(now))
	}
	var sample any
	if rss != nil {
		sample = *rss
	}
	return protocol.Message{
		"running": true, "phase": a.phase, "stopping": a.stopping,
		"max_active_turns": a.limits.MaxActiveTurns, "max_active_worker_turns": a.limits.MaxActiveWorkerTurns,
		"active_worker_turns": workers, "active_read_turns": len(a.slots) - workers,
		"queued_worker_turns": queued, "queued_read_turns": len(a.waiting) - queued,
		"oldest_worker_queue_ms": oldest[true], "oldest_non_worker_queue_ms": oldest[false],
		"app_rss_bytes": sample, "rss_backpressure": a.backpressure(rss),
	}
}
