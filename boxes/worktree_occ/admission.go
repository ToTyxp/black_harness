package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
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

func parallelSlotsExceeded(rows []worktree.ScopeLease, limit vocab.Integer, count int) bool {
	active := 0
	for _, row := range rows {
		if row.State == "ACTIVE" || row.State == "UNKNOWN" {
			active++
		}
	}
	// Compare against remaining capacity without overflowing the machine sum.
	return limit.Compare(vocab.IntegerOf(active)) < 0 || limit.SubInt(active).Compare(vocab.IntegerOf(count)) < 0
}

// ParallelLimitReached counts uncertain starts as occupied, including queued
// reservations on the same branch in a different run.
func ParallelLimitReached(state *State, run map[string]any, count int) (bool, error) {
	raw := run["branch_contract"].(map[string]any)["max_parallel"]
	if raw == nil {
		return false, nil
	}
	limit, ok := jsonstrict.IntegerValue(raw)
	if !ok {
		return false, vocab.NewError("state", "BAD_STATE_RECORD", "max_parallel")
	}
	rows, err := OpenFor(state, run["target_ref"].(string), nil)
	return parallelSlotsExceeded(rows, limit, count), err
}
