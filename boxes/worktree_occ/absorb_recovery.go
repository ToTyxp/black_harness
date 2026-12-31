package worktree_occ

import (
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// A claim selects an unreported result. Persist=false leaves publication and
// the report marker to the caller's single run snapshot.
type AbsorbClaim = func(run map[string]any, selected map[string]bool, persist bool) (*worktree.ScopeLease, error)

func absorbMap(value any) map[string]any {
	row, _ := value.(map[string]any)
	return row
}

func absorbSlice(run map[string]any, sid string) map[string]any {
	return absorbMap(absorbMap(run["slices"])[sid])
}

func absorbMismatch(id string) error { return vocab.NewError("lease", "LEASE_MISMATCH", id) }

func journalRows(run, pending map[string]any) ([]map[string]any, error) {
	if pending["mode"] == "absorb_group" {
		return PublicationPrefix(run, pending)
	}
	var rows []map[string]any
	for _, value := range absorbMap(run["slices"]) {
		row := absorbMap(absorbMap(value)["lease"])
		if len(row) > 0 && row["lease_id"] == pending["lease_id"] {
			rows = append(rows, row)
		}
	}
	if len(rows) != 1 || absorbMap(pending["slice_heads"])[rows[0]["slice_id"].(string)] != pending["landed_oid"] {
		return nil, absorbMismatch(run["run_id"].(string))
	}
	return rows, nil
}

func journalAttempt(run map[string]any, sid, id string) (map[string]any, error) {
	item := absorbSlice(run, sid)
	row, err := RequireOwner(run, item, id, "SUBMITTED")
	if err != nil {
		return nil, err
	}
	attempt := Latest(item)
	if len(attempt) == 0 || attempt["lease_id"] != id || attempt["generation"] != row["generation"] || attempt["pinned_oid"] != row["candidate_oid"] {
		return nil, absorbMismatch(sid)
	}
	return attempt, nil
}

func journalFailure(run, pending, failure map[string]any) (map[string]any, error) {
	sid, id := failure["slice_id"].(string), failure["lease_id"].(string)
	if _, exists := absorbMap(pending["slice_heads"])[sid]; exists {
		return nil, absorbMismatch(sid)
	}
	item := absorbSlice(run, sid)
	if absorbMap(item["lease"])["state"] == "ABORTED" {
		_, err := RequireOwner(run, item, id, "ABORTED")
		return nil, err
	}
	_, err := journalAttempt(run, sid, id)
	return failure, err
}

func lockAbsorbSlices(locks *Locks, runID string, ids map[string]bool) (func(), error) {
	var releases []func()
	release := func() {
		for _, f := range slices.Backward(releases) {
			f()
		}
	}
	for _, id := range slices.Sorted(maps.Keys(ids)) {
		unlock, err := locks.SliceLock(runID, id, true)
		if err != nil {
			release()
			return nil, err
		}
		releases = append(releases, unlock)
	}
	return release, nil
}

// RecoverLanding runs inside policy and run locks. On success the caller owns
// release, including when there was no journal and only abortSID was locked.
func RecoverLanding(repo string, state *State, run map[string]any, locks *Locks, abortSID string) (bool, func(), error) {
	pending, err := AbsorptionJournal(run)
	if err != nil {
		return false, nil, err
	}
	affected := map[string]bool{}
	var rows []map[string]any
	if pending != nil {
		rows, err = journalRows(run, pending)
		if err != nil {
			return false, nil, err
		}
		for _, row := range rows {
			affected[row["slice_id"].(string)] = true
		}
	}
	failure := absorbMap(pending["first_failure"])
	if len(failure) > 0 {
		affected[failure["slice_id"].(string)] = true
	}
	ids := maps.Clone(affected)
	if abortSID != "" {
		ids[abortSID] = true
	}
	unlock, err := lockAbsorbSlices(locks, run["run_id"].(string), ids)
	if err != nil {
		return false, nil, err
	}
	if pending == nil {
		return false, unlock, nil
	}
	settled, err := recoverPublication(repo, state, run, pending, rows, failure, affected)
	if err != nil {
		unlock()
		return false, nil, err
	}
	return settled && affected[abortSID], unlock, nil
}

func recoverPublication(repo string, state *State, run, pending map[string]any, rows []map[string]any, failure map[string]any, affected map[string]bool) (bool, error) {
	// A previously settled single member may still have one pending verdict.
	partial := run["pending_landing"] == nil && run["pending_f3_landing"] == nil
	if partial {
		if len(rows) != 1 {
			return false, absorbMismatch(run["run_id"].(string))
		}
		row := rows[0]
		if _, err := RequireOwner(run, absorbSlice(run, row["slice_id"].(string)), row["lease_id"].(string), "ABSORBED"); err != nil {
			return false, err
		}
		rows = nil
	}
	if err := RestoreGroup(run); err != nil {
		return false, err
	}
	for _, row := range rows {
		sid := row["slice_id"].(string)
		if _, ok := absorbMap(pending["slice_heads"])[sid]; !ok {
			return false, absorbMismatch(sid)
		}
		attempt, err := journalAttempt(run, sid, row["lease_id"].(string))
		if err != nil {
			return false, err
		}
		for _, key := range []string{"join_verify", "group_lease_ids", "group_landed_oid"} {
			delete(attempt, key)
		}
	}
	if len(failure) > 0 {
		sid := failure["slice_id"].(string)
		validated, err := journalFailure(run, pending, failure)
		if err != nil {
			return false, err
		}
		failure = validated
		if failure == nil {
			delete(affected, sid)
		}
	}
	if _, err := CheckInstance(state, run["target_ref"].(string), run["instance_id"].(string)); err != nil {
		return false, err
	}
	if partial {
		delete(pending, "first_failure")
		pending = nil
	} else if published, err := ReconcileLanding(repo, state, run); err != nil || !published {
		return false, err
	}
	_, err := settleAbsorption(repo, state, run, pending, rows, failure, nil, nil)
	return err == nil, err
}

func settleAbsorption(repo string, state *State, run, prepared map[string]any, rows []map[string]any, failure map[string]any, claim AbsorbClaim, drifted map[string]string) (map[string]any, error) {
	settled := map[string]bool{}
	for _, row := range rows {
		sid := row["slice_id"].(string)
		settled[sid] = true
		Transition(row, "ABSORBED", "", nil)
		attempt := Latest(absorbSlice(run, sid))
		if prepared["mode"] == "absorb_group" {
			attempt["join_verify"] = absorbMap(prepared["group_verifies"])[sid]
			attempt["group_lease_ids"] = slices.Clone(publicationIDs(prepared["lease_ids"]))
			attempt["group_landed_oid"] = prepared["landed_oid"]
		} else {
			attempt["join_verify"] = prepared["verify"]
		}
	}
	if failure != nil {
		sid := failure["slice_id"].(string)
		item := absorbSlice(run, sid)
		row, err := RequireOwner(run, item, failure["lease_id"].(string), "SUBMITTED")
		if err != nil {
			return nil, err
		}
		Transition(row, "ESCALATED", failure["reason"].(string), nil)
		for _, key := range []string{"join_verify", "failure_attribution"} {
			if failure[key] != nil {
				Latest(item)[key] = failure[key]
			}
		}
		settled[sid] = true
	}
	for id := range settled {
		absorbSlice(run, id)["reported"] = false
	}
	var selected *worktree.ScopeLease
	var err error
	if claim != nil {
		for id := range drifted {
			settled[id] = true
		}
		selected, err = claim(run, settled, false)
		if err != nil {
			return nil, err
		}
	}
	if prepared != nil {
		delete(prepared, "first_failure")
		delete(prepared, "anchor_lease")
		err = finishLanding(repo, state, run, prepared)
	} else {
		_, err = SaveRun(state, run)
	}
	if err != nil || selected == nil {
		return nil, err
	}
	return WaitReceipt(run, *selected)
}
