package worktree_occ

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"syscall"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
)

// DecodeRecord converts a stored object to its typed port representation.
// Attribute presence and state-specific invariants belong to the record owner.
func DecodeRecord(row map[string]any, dst any) error {
	raw, err := jsonstrict.Marshal(row)
	if err != nil {
		return err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	return decoder.Decode(dst)
}

// RecordMap uses the port's JSON field names, keeping integer generations exact.
func RecordMap(value any) (map[string]any, error) {
	raw, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	obj, err := jsonstrict.Decode(raw)
	if err != nil {
		return nil, err
	}
	row, ok := obj.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("Expected a JSON object, got %T", value)
	}
	return row, nil
}

func LeaseBinding(row map[string]any) map[string]any {
	out := make(map[string]any)
	for _, name := range []string{"request_id", "lease_id", "generation", "instance_id", "run_id", "slice_id", "attempt_id", "pool_instance_id", "thread_id", "turn_id"} {
		out[name] = row[name]
	}
	return out
}

func IsValidPID(pid any) bool {
	n, ok := pid.(int)
	return ok && n > 0 && n <= 1<<31-1
}

type hostState int

const (
	hostUncertain hostState = iota
	hostRunning
	hostGone
)

// An unrepresentable PID proves neither that the host is alive nor that
// reclaiming its write scope is safe. Signal zero checks existence only.
func probeHost(pid any, probe func(int, syscall.Signal) error) (hostState, error) {
	if !IsValidPID(pid) {
		return hostUncertain, nil
	}
	err := probe(pid.(int), 0)
	switch {
	case err == nil || errors.Is(err, syscall.EPERM):
		return hostRunning, nil
	case errors.Is(err, syscall.ESRCH):
		return hostGone, nil
	default:
		return hostUncertain, err
	}
}

func HostExited(pid any) bool {
	state, _ := probeHost(pid, syscall.Kill)
	return state == hostGone
}

func Projected(row map[string]any) (worktree.ScopeLease, error) {
	return projectLease(row, syscall.Kill)
}

func projectLease(row map[string]any, probe func(int, syscall.Signal) error) (worktree.ScopeLease, error) {
	var lease worktree.ScopeLease
	if err := DecodeRecord(row, &lease); err != nil {
		return worktree.ScopeLease{}, err
	}
	if lease.State == worktree.LeaseActive {
		host, err := probeHost(row["job_pid"], probe)
		if err != nil {
			return worktree.ScopeLease{}, err
		}
		if host != hostRunning {
			lease.State, lease.Detail = worktree.LeaseUnknown, "JOB_HOST_LOST"
		}
	}
	return lease, nil
}
