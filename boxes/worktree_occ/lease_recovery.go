package worktree_occ

import (
	"cmp"
	"slices"
)

func affectedByPoolLoss(row map[string]any, pool, origin string) bool {
	return row["state"] == "ACTIVE" && (row["pool_instance_id"] == pool || row["lease_id"] == origin)
}

func markPoolLost(locks *Locks, run map[string]any, affected []map[string]any, pool, origin string) error {
	runID := leaseText(run["run_id"])
	release, err := locks.RunLock(runID)
	if err != nil {
		return err
	}
	defer release()
	slices.SortFunc(affected, func(a, b map[string]any) int { return cmp.Compare(leaseText(a["slice_id"]), leaseText(b["slice_id"])) })
	for _, row := range affected {
		unlock, err := locks.SliceLock(runID, leaseText(row["slice_id"]), false)
		if err != nil {
			return err
		}
		if row["lease_id"] == origin && leaseText(row["pool_instance_id"]) == "" {
			row["pool_instance_id"] = pool
		}
		Transition(row, "UNKNOWN", "POOL_EXITED", nil)
		unlock()
	}
	_, err = SaveRun(locks.state, run)
	return err
}

// PoolLost marks every active lease on the lost pool as uncertain. Persist a
// run only after all affected slice locks have been acquired successfully.
func PoolLost(state *State, pool, origin string) error {
	locks := state.Locks()
	release, err := locks.PolicyLock()
	if err != nil {
		return err
	}
	defer release()
	runs, err := state.HotRuns()
	if err != nil {
		return err
	}
	for _, run := range runs {
		var affected []map[string]any
		for _, raw := range leaseObject(run["slices"]) {
			row := leaseObject(leaseObject(raw)["lease"])
			if affectedByPoolLoss(row, pool, origin) {
				affected = append(affected, row)
			}
		}
		if len(affected) > 0 {
			if err := markPoolLost(locks, run, affected, pool, origin); err != nil {
				return err
			}
		}
	}
	return nil
}

func unreportedAbsorption(item map[string]any) bool {
	row := leaseObject(item["lease"])
	return row["state"] == "ABSORBED" && Unreported(item, row)
}

func retireReceipts(locks *Locks, runID string, sids []string) error {
	release, err := locks.RunLock(runID)
	if err != nil {
		return err
	}
	defer release()
	run, err := locks.state.Run(runID, true)
	if err != nil {
		return err
	}
	items := leaseObject(run["slices"])
	changed := false
	for _, sid := range sids {
		item := leaseObject(items[sid])
		if unreportedAbsorption(item) {
			unlock, err := locks.SliceLock(runID, sid, false)
			if err != nil {
				return err
			}
			item["reported"] = true
			changed = true
			unlock()
		}
	}
	if changed {
		_, err = SaveRun(locks.state, run)
	}
	return err
}

func RetireReportedAbsorbed(locks *Locks, target, instanceID, excludeRunID string) error {
	runs, err := locks.state.HotRuns()
	if err != nil {
		return err
	}
	for _, run := range runs {
		runID := leaseText(run["run_id"])
		if runID == excludeRunID || !matchesLeaseRun(run, target, instanceID) {
			continue
		}
		var sids []string
		for sid, raw := range leaseObject(run["slices"]) {
			if unreportedAbsorption(leaseObject(raw)) {
				sids = append(sids, sid)
			}
		}
		if len(sids) > 0 {
			slices.Sort(sids)
			if err := retireReceipts(locks, runID, sids); err != nil {
				return err
			}
		}
	}
	return nil
}
