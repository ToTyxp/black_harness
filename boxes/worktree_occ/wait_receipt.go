package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func publishedLanding(run map[string]any) map[string]any {
	if landing := rowMap(run["landed"]); len(landing) > 0 {
		return landing
	}
	return rowMap(run["partial_landed"])
}

// WaitReceipt reports local and join verification only from the turn that
// settled this lease. A later retry cannot supply the earlier lease's evidence.
func WaitReceipt(run map[string]any, lease worktree.ScopeLease) (map[string]any, error) {
	summary, err := RecordMap(lease)
	if err != nil {
		return nil, err
	}
	item := rowMap(rowMap(run["slices"])[lease.SliceID])
	if item == nil {
		return nil, vocab.NewError("state", "SLICE_NOT_FOUND", lease.SliceID)
	}
	absorbed, escalated := lease.State == worktree.LeaseAbsorbed, lease.State == worktree.LeaseEscalated
	summary["ok"] = absorbed
	if escalated {
		summary["reason"] = lease.Detail
	}
	landing := publishedLanding(run)
	if absorbed {
		oid, ok := rowMap(landing["slice_heads"])[lease.SliceID]
		if !ok {
			return nil, vocab.NewError("state", "BAD_STATE_RECORD", lease.SliceID)
		}
		summary["landed_oid"] = oid
	}
	attempt := Latest(item)
	turn := rowMap(attempt["turn"])
	if attempt["lease_id"] != lease.LeaseID || turn == nil {
		return summary, nil
	}
	if missing, _ := specStrings(attempt["missing_context_refs"]); len(missing) > 0 {
		summary["missing_context_refs"] = specArray(missing)
	}
	if local, ok := attempt["local_verify"]; ok {
		summary["local_verify"] = local
	}
	if join, ok := attempt["join_verify"]; ok && (absorbed || escalated) {
		summary["verify"], summary["join_verify"] = join, join
	}
	if absorbed {
		ids, _ := specStrings(attempt["group_lease_ids"])
		oid := attempt["group_landed_oid"]
		if attempt["group_lease_ids"] == nil {
			included, _ := specStrings(landing["lease_ids"])
			if landing["mode"] == "absorb_group" && slices.Contains(included, lease.LeaseID) {
				ids, oid = included, landing["landed_oid"]
			} else {
				ids, oid = []string{lease.LeaseID}, summary["landed_oid"]
			}
		}
		summary["group_lease_ids"], summary["group_landed_oid"] = specArray(ids), oid
	}
	if escalated {
		if cause, ok := attempt["failure_attribution"]; ok {
			summary["failure_attribution"] = cause
		} else if local := rowMap(attempt["local_verify"]); local != nil && local["ok"] == false {
			tree := attempt["pinned_oid"]
			if !suppliedString(tree) {
				tree = specOptional(lease.CandidateOID)
			}
			summary["failure_attribution"] = map[string]any{
				"failure_class": "local_candidate_failure", "tree_oid": tree,
				"failed_cmd": local["command"], "contributing_slices": []any{lease.SliceID},
			}
		}
	}
	summary["worker_state"], summary["summary"], summary["fence_ok"] = turn["worker_state"], turn["summary"], attempt["fence_ok"]
	return summary, nil
}
