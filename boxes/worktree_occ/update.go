package worktree_occ

import (
	"maps"
	"reflect"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func validateSliceIDs(runID, sliceID string) error {
	if _, err := vocab.ParseRunID(runID, "worktree"); err != nil {
		return err
	}
	_, err := vocab.ParseSliceID(sliceID, "worktree")
	return err
}

// A claimed group participant may have moved into the publication journal.
// A failed launch releases its reservation only after the host acknowledges it.
func specReservation(item map[string]any) (map[string]any, error) {
	if _, reserved := item["reservation"]; !reserved {
		return nil, nil
	}
	row := rowMap(item["lease"])
	sid, _ := item["slice_id"].(string)
	if row != nil && row["state"] == "ESCALATED" && row["detail"] == "JOB_HOST_START_FAILED" && len(sliceRounds(item)) == 0 {
		if item["host_released"] != true {
			return nil, vocab.NewError("lease", "LEASE_REQUIRED", sid)
		}
		return nil, nil
	}
	if item["claimed"] == true {
		return nil, nil
	}
	if row == nil {
		return nil, vocab.NewError("lease", "LEASE_REQUIRED", sid)
	}
	return row, nil
}

func updateOwner(run map[string]any, sid string, patch map[string]any) (item, row map[string]any, err error) {
	item = rowMap(rowMap(run["slices"])[sid])
	row, err = specReservation(item)
	if err != nil {
		return nil, nil, err
	}
	if row == nil {
		item, err = ItemFor(run, sid)
		if err != nil {
			return nil, nil, err
		}
		return item, nil, PrepareManual(run, item)
	}
	ticket, err := Projected(row)
	if err != nil {
		return nil, nil, err
	}
	if _, scope := patch["scope"]; ticket.State != worktree.LeaseActive || !scope || len(patch) != 1 {
		return nil, nil, vocab.NewError("lease", "LEASE_REQUIRED", sid)
	}
	_, err = RequireOwner(run, item, ticket.LeaseID, "ACTIVE")
	return item, row, err
}

func checkScopeUpdate(state *State, run, item, row, value map[string]any) error {
	if !reflect.DeepEqual(value["scope"], rowMap(item["spec"])["scope"]) {
		allowed, _ := specStrings(rowMap(value["scope"])["allowed"])
		exclude, _ := row["lease_id"].(string)
		if err := RequireAvailable(state, run, allowed, exclude); err != nil {
			return err
		}
		if row != nil {
			if len(allowed) == 0 {
				return vocab.NewError("spec", "SPEC_INCOMPLETE", "scope")
			}
			row["write_scope"] = specArray(allowed)
		}
	}
	target, _ := run["target_ref"].(string)
	branch, err := LoadBranchSnapshot(state, target)
	if err != nil {
		return err
	}
	if branch != nil && branch.InstanceID == run["instance_id"] {
		required, err := ProtectionKeys(branch.Contract.Protect)
		if err != nil || !CoversProtection(value, required) {
			return vocab.NewError("spec", "BRANCH_PROTECTION_REQUIRED", "The updated scope must include the current branch protection.")
		}
	}
	return nil
}

func (e *WorktreeOccEngine) UpdateSpec(repo, runID, sliceID string, patch map[string]any) (map[string]any, error) {
	if err := validateSliceIDs(runID, sliceID); err != nil {
		return nil, err
	}
	if patch == nil {
		return nil, vocab.NewError("spec", "INVALID_SPEC_PATCH", "Expected a specification patch object")
	}
	_, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	release, err := state.Locks().SliceTransaction(runID, sliceID, false)
	if err != nil {
		return nil, err
	}
	defer release()
	run, err := state.Run(runID, true)
	if err != nil {
		return nil, err
	}
	return updateSlice(state, run, sliceID, patch)
}

func updateSlice(state *State, run map[string]any, sid string, patch map[string]any) (map[string]any, error) {
	target, _ := run["target_ref"].(string)
	if _, err := RequireActiveBranch(state, target, run, nil); err != nil {
		return nil, err
	}
	item, row, err := updateOwner(run, sid, patch)
	if err != nil {
		return nil, err
	}
	if err := RequireOpen(run, item, false, false); err != nil {
		return nil, err
	}
	value, err := PatchedSpec(item, run, patch)
	if err != nil {
		return nil, err
	}
	if err := checkScopeUpdate(state, run, item, row, value); err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(item["spec"], value) {
		version, _ := item["spec_version"].(int)
		maps.Copy(item, specSnapshot(value, version+1))
		if _, err := SaveRun(state, run); err != nil {
			return nil, err
		}
	}
	return map[string]any{
		"run_id": run["run_id"], "slice_id": sid, "spec_version": item["spec_version"],
		"spec": value, "missing": specArray(MissingSpec(run, item)),
	}, nil
}
