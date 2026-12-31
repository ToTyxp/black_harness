package worktree_occ

import (
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
)

func sharesLostHost(item, peer, row map[string]any) bool {
	return item["claimed"] == true && peer["state"] == "ACTIVE" && peer["job_pid"] == row["job_pid"]
}

// Recheck after acquiring the policy and run locks. An unclaimed ticket's
// PID may still refer to a submitting process that has already exited.
func parkLost(state *State, lease worktree.ScopeLease) (worktree.ScopeLease, error) {
	locks := state.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		return worktree.ScopeLease{}, err
	}
	defer policy()
	runLock, err := locks.RunLock(lease.RunID)
	if err != nil {
		return worktree.ScopeLease{}, err
	}
	defer runLock()
	run, item, row, err := LoadOwned(state, lease.RunID, lease.SliceID, lease.LeaseID)
	if err != nil {
		return worktree.ScopeLease{}, err
	}
	current, err := Projected(row)
	if err != nil || current.State != worktree.LeaseUnknown || row["state"] != "ACTIVE" || item["claimed"] != true {
		return current, err
	}
	items := leaseObject(run["slices"])
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		sibling := leaseObject(items[sid])
		peer := leaseObject(sibling["lease"])
		if sharesLostHost(sibling, peer, row) {
			release, err := locks.SliceLock(lease.RunID, sid, false)
			if err != nil {
				return worktree.ScopeLease{}, err
			}
			defer release()
			Transition(peer, "UNKNOWN", "JOB_HOST_LOST", nil)
		}
	}
	if _, err := SaveRun(state, run); err != nil {
		return worktree.ScopeLease{}, err
	}
	return Projected(row)
}

func claimReceipt(state *State, run map[string]any, wanted []string, candidates map[string]bool, persist bool) (*worktree.ScopeLease, error) {
	items := leaseObject(run["slices"])
	for _, sid := range leaseScope(run["planned_slices"]) {
		if !candidates[sid] {
			continue
		}
		item := leaseObject(items[sid])
		current := leaseObject(item["lease"])
		if len(wanted) > 0 && !slices.Contains(wanted, leaseText(current["lease_id"])) {
			continue
		}
		if Unreported(item, current) {
			item["reported"] = true
			if persist {
				if _, err := SaveRun(state, run); err != nil {
					return nil, err
				}
			}
		} else if len(wanted) == 0 {
			continue
		}
		lease, err := Projected(current)
		if err != nil {
			return nil, err
		}
		return &lease, nil
	}
	return nil, nil
}
