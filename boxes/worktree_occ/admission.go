package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// RequireIdle runs under the slice lock before a caller changes ownership.
func RequireIdle(item map[string]any) error {
	attempt := Latest(item)
	if attempt["state"] == "started" && IsValidPID(attempt["owner_pid"]) && !HostExited(attempt["owner_pid"]) {
		return vocab.NewError("lock", "SLICE_LOCK_BUSY", item["slice_id"].(string))
	}
	return nil
}

func parallelSlotsExceeded(rows []worktree.ScopeLease, limit, count int) bool {
	active := 0
	for _, row := range rows {
		if row.State == "ACTIVE" || row.State == "UNKNOWN" {
			active++
		}
	}
	return active+count > limit
}

// ParallelLimitReached counts uncertain starts as occupied, including queued
// reservations on the same branch in a different run.
func ParallelLimitReached(state *State, run map[string]any, count int) (bool, error) {
	limit, ok := run["branch_contract"].(map[string]any)["max_parallel"].(int)
	if !ok {
		return false, nil
	}
	rows, err := OpenFor(state, run["target_ref"].(string), nil)
	return parallelSlotsExceeded(rows, limit, count), err
}
