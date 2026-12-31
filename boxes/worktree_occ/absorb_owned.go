package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func LoadOwned(state *State, runID, sid, leaseID string) (run, item, row map[string]any, err error) {
	run, err = state.Run(runID, true)
	if err != nil {
		return nil, nil, nil, err
	}
	item, row, err = ownedLease(state, run, sid, leaseID)
	return run, item, row, err
}

func ownedLease(state *State, run map[string]any, sid, leaseID string) (map[string]any, map[string]any, error) {
	items, _ := run["slices"].(map[string]any)
	item, _ := items[sid].(map[string]any)
	row, _ := item["lease"].(map[string]any)
	if row["lease_id"] != leaseID {
		return nil, nil, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	status, _ := row["state"].(string)
	if _, err := RequireOwner(run, item, leaseID, status); err != nil {
		return nil, nil, err
	}
	// A terminal receipt remains readable after shrinking the branch scope.
	var scope []string
	if worktree.LeaseState(status).Open() {
		scope = publicationIDs(row["write_scope"])
	}
	_, err := RequireActiveBranch(state, run["target_ref"].(string), run, scope)
	return item, row, err
}

func publicationIDs(raw any) []string {
	if ids, ok := raw.([]string); ok {
		return slices.Clone(ids)
	}
	list, _ := raw.([]any)
	ids := make([]string, len(list))
	for i, item := range list {
		ids[i], _ = item.(string)
	}
	return ids
}

// PublicationPrefix checks both the order of the reserved leases and the
// verification set. A slice-held failure is outside the publication prefix.
func PublicationPrefix(run, pending map[string]any) ([]map[string]any, error) {
	rows, err := GroupRows(run, pending)
	if err != nil {
		return nil, err
	}
	ids := publicationIDs(pending["lease_ids"])
	n := len(ids)
	if failure, ok := pending["first_failure"].(map[string]any); ok {
		items, _ := run["slices"].(map[string]any)
		sid, _ := failure["slice_id"].(string)
		item, _ := items[sid].(map[string]any)
		if item["lease"] == nil {
			id, _ := failure["lease_id"].(string)
			ids = append(ids, id)
		}
	}
	checks, _ := pending["group_verifies"].(map[string]any)
	if n == 0 || len(rows) < 2 || len(rows) != len(ids) || len(checks) != n {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", run["run_id"].(string))
	}
	seen, verified := map[string]bool{}, map[string]bool{}
	for i, row := range rows {
		sid, _ := row["slice_id"].(string)
		_, checked := checks[sid]
		if ids[i] == "" || seen[ids[i]] || row["lease_id"] != ids[i] || (i < n && (!checked || verified[sid])) {
			return nil, vocab.NewError("lease", "LEASE_MISMATCH", run["run_id"].(string))
		}
		seen[ids[i]] = true
		verified[sid] = true
	}
	return rows[:n], nil
}
