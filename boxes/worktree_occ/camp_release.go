package worktree_occ

import "os"

func unstartedJob(attempt map[string]any, id string) bool {
	if len(attempt) == 0 {
		return true
	}
	states := leaseObject(attempt["attempt_states"])
	return attempt["lease_id"] == id && states != nil && len(states) == 0
}

// releaseJob only settles the generation still owned by this process. An
// interrupted worker with any start evidence must retain its reservation.
func releaseJob(state *State, runID, sid, id, reason string) error {
	release, err := state.Locks().SliceTransaction(runID, sid, false)
	if err != nil {
		return err
	}
	defer release()
	run, err := state.Run(runID, true)
	if err != nil {
		return err
	}
	item := leaseObject(leaseObject(run["slices"])[sid])
	row := leaseObject(item["lease"])
	if row["lease_id"] != id || row["job_pid"] != os.Getpid() {
		return nil
	}
	item["host_released"] = true
	if row["state"] == "ACTIVE" {
		if unstartedJob(Latest(item), id) && leaseText(row["pool_instance_id"]) == "" {
			Transition(row, "ESCALATED", reason, nil)
		} else {
			Transition(row, "UNKNOWN", "JOB_INTERRUPTED", nil)
		}
	}
	_, err = SaveRun(state, run)
	return err
}
