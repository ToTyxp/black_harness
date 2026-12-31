package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/worktree"
)

func AbsorptionJournal(run map[string]any) (map[string]any, error) {
	pending, err := PendingLanding(run)
	if err != nil {
		return nil, err
	}
	if len(pending) > 0 {
		if leaseHas(pending, "lease_id") || pending["mode"] == "absorb_group" {
			return pending, nil
		}
		return nil, nil
	}
	partial := leaseObject(run["partial_landed"])
	if leaseHas(partial, "lease_id") && leaseHas(partial, "first_failure") {
		return partial, nil
	}
	return nil, nil
}

func Unreported(item, row map[string]any) bool {
	if row["state"] == "ABSORBED" {
		if reported, exists := item["reported"]; exists {
			return reported == false
		}
		return len(leaseScope(Latest(item)["group_lease_ids"])) > 0
	}
	return row["state"] == "ESCALATED" && item["reported"] != true
}

func wantedLease(row map[string]any, outstanding bool, wanted []string) bool {
	if len(wanted) > 0 {
		return slices.Contains(wanted, leaseText(row["lease_id"]))
	}
	return outstanding || openLeaseRow(row)
}

func journalParticipants(run, pending map[string]any) (map[string]map[string]any, error) {
	if pending == nil {
		return nil, nil
	}
	rows, err := GroupRows(run, pending)
	if err != nil {
		return nil, err
	}
	participants := make(map[string]map[string]any)
	for _, row := range rows {
		participants[leaseText(row["slice_id"])] = row
	}
	return participants, nil
}

func matchesLeaseRun(run map[string]any, target, instanceID string) bool {
	return run["target_ref"] == target && run["instance_id"] == instanceID && leaseHas(run, "request")
}

// PendingLeases lists journals to reconcile first. Settled receipts precede
// submitted work, which in turn precedes other requested or open tickets.
func PendingLeases(state *State, target, instanceID string, wanted []string) ([]string, []worktree.ScopeLease, error) {
	runs, err := state.HotRuns()
	if err != nil {
		return nil, nil, err
	}
	return pendingFromRuns(runs, target, instanceID, wanted)
}

func pendingFromRuns(runs []map[string]any, target, instanceID string, wanted []string) ([]string, []worktree.ScopeLease, error) {
	var journals []string
	var ready, submitted, other []worktree.ScopeLease
	for _, run := range runs {
		if !matchesLeaseRun(run, target, instanceID) {
			continue
		}
		pending, err := AbsorptionJournal(run)
		if err != nil {
			return nil, nil, err
		}
		participants, err := journalParticipants(run, pending)
		if err != nil {
			return nil, nil, err
		}
		matched := false
		items := leaseObject(run["slices"])
		for _, sid := range leaseScope(run["planned_slices"]) {
			item := leaseObject(items[sid])
			row := participants[sid]
			if row == nil {
				row = leaseObject(item["lease"])
			}
			if row == nil {
				continue
			}
			outstanding := Unreported(item, row)
			if !wantedLease(row, outstanding, wanted) {
				continue
			}
			matched = true
			lease, err := Projected(row)
			if err != nil {
				return nil, nil, err
			}
			switch {
			case outstanding:
				ready = append(ready, lease)
			case row["state"] == "SUBMITTED":
				submitted = append(submitted, lease)
			default:
				other = append(other, lease)
			}
		}
		if matched && pending != nil {
			journals = append(journals, leaseText(run["run_id"]))
		}
	}
	return journals, slices.Concat(ready, submitted, other), nil
}
