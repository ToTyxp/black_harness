package codexrunner

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/apphold"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
)

func controlWindow() time.Duration {
	return defaults.ControlTimeout + time.Duration(modelpolicy.Default().Timeouts["detach_sec"]*float64(time.Second))
}
func nullable[T any](v *T) any {
	if v == nil {
		return nil
	}
	return *v
}
func asString(s *string) string { v, _ := nullable(s).(string); return v }

func (r *CodexRunner) RecordedStop(id runner.AttemptIdentity, pool, thread, turn *string) (runner.StopConfirmation, error) {
	b := runner.PoolBinding{PoolInstanceID: asString(pool), ThreadID: thread, TurnID: turn, LeaseID: id.LeaseID, Generation: id.Generation}
	return stops.ReadStop(r.options.ConfigDir, id.RequestID, id.AttemptID, b, r.poolReleased), nil
}

func (r *CodexRunner) poolReleased(previous string) bool {
	lock, err := r.tryLock(transport.Lock, false)
	if err != nil {
		return false
	}
	if lock != nil {
		defer lock.Close()
		free, err := apphold.Released(r.options.ConfigDir)
		return err == nil && free
	}
	status := r.status()
	id := status["pool_instance_id"]
	return status["running"] == true && nonblank(id) && previous != id
}

func (r *CodexRunner) ConfirmTurnStopped(binding runner.PoolBinding) (runner.StopConfirmation, error) {
	return r.control("confirm_stopped", binding, nil, false), nil
}

func (r *CodexRunner) InterruptTurn(pool *string, leaseID string, generation int, thread, turn, request, attempt *string, allowFence bool) (runner.StopConfirmation, error) {
	b := runner.PoolBinding{PoolInstanceID: asString(pool), LeaseID: leaseID, Generation: generation, ThreadID: thread, TurnID: turn}
	if request == nil && attempt == nil && pool != nil && !allowFence {
		return r.control("interrupt", b, nil, false), nil
	}
	id, err := runner.NewAttemptIdentity(asString(request), asString(attempt), leaseID, generation)
	if err != nil {
		return runner.StopConfirmation{Reason: "binding_unknown"}, nil
	}
	return r.control("interrupt", b, &id, allowFence), nil
}

func (r *CodexRunner) control(action string, b runner.PoolBinding, id *runner.AttemptIdentity, allowFence bool) runner.StopConfirmation {
	request := message{"action": action, "pool_instance_id": nil, "thread_id": nullable(b.ThreadID), "turn_id": nullable(b.TurnID), "lease_id": b.LeaseID, "generation": b.Generation}
	if b.PoolInstanceID != "" {
		request["pool_instance_id"] = b.PoolInstanceID
	}
	if id != nil {
		request["request_id"] = id.RequestID
		request["attempt_id"] = id.AttemptID
	}
	if allowFence {
		request["allow_unstarted_fence"] = true
	}
	unavailable := runner.StopConfirmation{Reason: "pool_unavailable"}
	conn, stream, err := transport.Exchange(r.options.Transport, r.options.ConfigDir, request, defaults.ControlTimeout, nil, nil)
	if err != nil {
		return unavailable
	}
	defer conn.Close()
	timeout := controlWindow()
	data, err := stream.Read(&timeout, nil)
	if err != nil {
		return unavailable
	}
	return verifyStop(data, b, id)
}

func verifyStop(data message, b runner.PoolBinding, id *runner.AttemptIdentity) runner.StopConfirmation {
	unknown := runner.StopConfirmation{Reason: "binding_mismatch"}
	if _, ok := data["confirmed"].(bool); !ok {
		return unknown
	}
	var result runner.StopConfirmation
	body, err := json.Marshal(data)
	if err != nil {
		return unknown
	}
	decode := json.NewDecoder(bytes.NewReader(body))
	decode.DisallowUnknownFields()
	if err := decode.Decode(&result); err != nil {
		return runner.StopConfirmation{Reason: "pool_unavailable"}
	}
	if b.PoolInstanceID != "" && b.PoolInstanceID != asString(result.PoolInstanceID) && (result.Confirmed || result.Unstarted != nil) {
		return unknown
	}
	if result.Reason == "not_started" || result.Unstarted != nil {
		if id == nil || b.ThreadID != nil || b.TurnID != nil || !result.ProvesUnstarted(*id) {
			return unknown
		}
	} else if result.Confirmed && (!boundIDs(result) || b.ThreadID != nil && *b.ThreadID != asString(result.ThreadID) || b.TurnID != nil && *b.TurnID != asString(result.TurnID)) {
		return unknown
	}
	return result
}

func boundIDs(p runner.StopConfirmation) bool {
	return nonblank(nullable(p.PoolInstanceID)) && nonblank(nullable(p.ThreadID)) && nonblank(nullable(p.TurnID))
}

type processes map[int]bool

func (p processes) observe(status message) error {
	if status["running"] == true || status["stopping"] == true {
		pid, _ := status["pid"].(int)
		if pid <= 0 {
			return errors.New("Invalid Codex pool pid")
		}
		p[pid] = true
	}
	return nil
}
func (p processes) gone() bool {
	for pid := range p {
		if pid > 1<<31-1 || syscall.Kill(pid, 0) != syscall.ESRCH {
			return false
		}
	}
	return true
}

func pollBefore(deadline time.Time) bool {
	remaining := time.Until(deadline)
	if remaining <= 0 {
		return false
	}
	time.Sleep(min(remaining, defaults.PoolLockPoll))
	return time.Now().Before(deadline)
}

func endTime(timeoutSec float64) time.Time {
	return time.Now().Add(time.Duration(max(timeoutSec, 0) * float64(time.Second)))
}

func (r *CodexRunner) DrainPool(timeoutSec float64) (bool, error) {
	return r.drainUntil(endTime(timeoutSec)), nil
}
func (r *CodexRunner) drainUntil(deadline time.Time) bool {
	observed := processes{}
	stopping := false
	for {
		lock, err := r.tryLock(transport.Lock, false)
		if err != nil {
			return os.IsNotExist(err) && len(observed) == 0
		}
		if lock != nil {
			if observed.gone() {
				defer lock.Close()
				return apphold.Reap(r.options.ConfigDir, deadline, "")
			}
			lock.Close()
		} else if remaining := time.Until(deadline); remaining > 0 {
			action := "stop"
			if stopping {
				action = "status"
			}
			status := transport.Control(r.options.Transport, r.options.ConfigDir, action, remaining)
			if observed.observe(status) != nil {
				return false
			}
			stopping = stopping || status["stopping"] == true
		}
		if !pollBefore(deadline) {
			return false
		}
	}
}

func (r *CodexRunner) DrainUnderLaunchLock(swap func() error, timeoutSec float64) error {
	deadline := endTime(timeoutSec)
	if err := os.MkdirAll(r.options.ConfigDir, 0700); err != nil {
		return err
	}
	for {
		gate, err := r.tryLock(transport.LaunchLock, true)
		if err != nil {
			return err
		}
		if gate != nil {
			defer gate.Close()
			if !r.drainUntil(deadline) || time.Now().After(deadline) {
				return errors.New("Codex pool failed to drain within timeout; aborting pointer switch")
			}
			return swap()
		}
		if !pollBefore(deadline) {
			return errors.New("Could not acquire Codex pool launch lock within timeout")
		}
	}
}
