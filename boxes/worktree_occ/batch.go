package worktree_occ

import (
	"path/filepath"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func batchReceipt(state *State, run map[string]any) (map[string]any, error) {
	projected, err := projectRun(state, run)
	if err != nil {
		return nil, err
	}
	return map[string]any{"run_id": run["run_id"], "run": projected}, nil
}

func specSnapshot(value map[string]any, version int) map[string]any {
	fields := map[string]any{"spec": value, "spec_version": version}
	if _, ok := value["edits"]; ok {
		fields["inline_edits"] = true
	}
	return fields
}

func checkReplay(state *State, run map[string]any, target, goal string, manifest SliceManifest) error {
	id, _ := run["run_id"].(string)
	if _, submitted := run["request"]; submitted {
		return vocab.NewError("lease", "LEASE_REQUIRED", id)
	}
	requested, exists := run["requested_goal"]
	if !exists {
		requested = run["goal"]
	}
	projected := map[string]any{}
	for sid, raw := range rowMap(run["manifest"]) {
		spec, err := SpecFields(rowMap(raw))
		if err != nil {
			return err
		}
		projected[sid] = spec
	}
	planned, _ := specStrings(run["planned_slices"])
	if run["target_ref"] != target || requested != goal || !reflect.DeepEqual(projected, manifest.Specs) || !slices.Equal(planned, manifest.Order) {
		return vocab.NewError("batch-init", "RUN_MANIFEST_CONFLICT", id)
	}
	if run["landed"] == nil {
		identity, err := Instance(state, target)
		if err != nil {
			return err
		}
		if identity != run["instance_id"] {
			return vocab.NewError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
		}
	}
	return nil
}

func (e *WorktreeOccEngine) BatchInit(repo string, opts worktree.BatchInitOptions) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	var requested string
	if opts.RunID == nil {
		requested = UUID4Hex()
	} else {
		requested = *opts.RunID
	}
	id, err := vocab.ParseRunID(requested, "batch-init")
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(opts.Branch)
	if err != nil {
		return nil, err
	}
	runID := string(id)
	manifest, err := BuildManifest(repo, opts.Slices, runID)
	if err != nil {
		return nil, err
	}
	release, err := BranchPolicy(repo, state, target, runID)
	if err != nil {
		return nil, err
	}
	defer release()
	if _, err = RequireActiveBranch(state, target, nil, nil); err != nil {
		return nil, err
	}
	run, err := state.Run(runID, false)
	if err != nil {
		return nil, err
	}
	if run == nil {
		if _, err = e.initRun(repo, state, runID, target, opts.Goal, manifest, true); err != nil {
			return nil, err
		}
	} else if err = checkReplay(state, run, target, opts.Goal, manifest); err != nil {
		return nil, err
	}
	return savedBatchReceipt(state, runID)
}

func savedBatchReceipt(state *State, runID string) (map[string]any, error) {
	run, err := state.Run(runID, true)
	if err != nil {
		return nil, err
	}
	return batchReceipt(state, run)
}

func (e *WorktreeOccEngine) initRun(repo string, state *State, runID, target, goal string, manifest SliceManifest, persist bool) (map[string]any, error) {
	if e.Fence != nil {
		if err := e.Fence(filepath.Join(repo, ".git")); err != nil {
			return nil, err
		}
	}
	taken, err := state.RunNameTaken(runID)
	if err != nil {
		return nil, err
	}
	if taken {
		return nil, vocab.NewError("batch-init", "RUN_ID_CASE_CONFLICT", runID)
	}
	child, _, base, branch, err := Child(repo, state, target, snapshot.DefaultBranchContract(), worktree.DefaultCoordinator)
	if err != nil {
		return nil, err
	}
	return startBranchRun(state, runID, goal, child, base, *branch, manifest, persist)
}

func startBranchRun(state *State, runID, goal, child, base string, branch worktree.BranchInstanceSnapshot, manifest SliceManifest, persist bool) (map[string]any, error) {
	target := string(branch.TargetRef)
	delegation, err := RequireActiveBranch(state, target, nil, nil)
	if err != nil {
		return nil, err
	}
	if branch.MergedVerifiedSHA != nil && *branch.MergedVerifiedSHA != "" {
		return nil, vocab.NewError("batch-init", "BRANCH_INSTANCE_SEALED", target)
	}
	contract, err := StoredContract(branch.Contract)
	if err != nil {
		return nil, err
	}
	items := map[string]any{}
	run := map[string]any{
		"created_at": UTCNow(), "run_id": runID, "target_ref": target, "goal": goal,
		"requested_goal": goal, "base_sha": base, "instance_id": branch.InstanceID,
		"contract_version": branch.ContractVersion, "branch_contract": contract,
		"child_wt": child, "planned_slices": specArray(manifest.Order), "manifest": manifest.Specs, "slices": items,
		"pending_landing": nil, "pending_f3_landing": nil, "landed": nil, "partial_landed": nil,
	}
	if branch.Contract.Goal != "" {
		run["goal"] = branch.Contract.Goal
	}
	if delegation != nil {
		run["delegation_generation"] = delegation.Generation
		for _, id := range manifest.Order {
			allowed, _ := specStrings(rowMap(rowMap(manifest.Specs[id])["scope"])["allowed"])
			covered, err := CoversDelegationScope(allowed, delegation.WriteScope)
			if err != nil {
				return nil, err
			}
			if !covered {
				return nil, vocab.NewError("delegate", "OUTSIDE_DELEGATION_SCOPE", target)
			}
		}
	}
	if len(branch.Reviews) > 0 {
		last := branch.Reviews[len(branch.Reviews)-1]
		if last.ContractVersion == branch.ContractVersion && last.Verdict == "ISSUES_FOUND" && PlanMatches(branch.Contract.Plan, last) {
			run["prior_review"] = last.OutPath
		}
	}
	for _, id := range manifest.Order {
		value, err := BindSpec(rowMap(manifest.Specs[id]), run)
		if err != nil {
			return nil, err
		}
		item := specSnapshot(value, 1)
		item["slice_id"], item["base_sha"], item["head_sha"], item["ready"] = id, base, base, true
		item["wt_real"], item["rounds"], item["generation"], item["attempts_used"] = WorkerPath(state, runID, id), []any{}, 1, 0
		for _, key := range []string{"session_id", "pending_stage", "staged_oid", "staged_round_id", "pending_recast", "pending_rebase", "pending_f3_rebase"} {
			item[key] = nil
		}
		items[id] = item
	}
	if persist {
		if _, err := SaveRun(state, run); err != nil {
			return nil, err
		}
	}
	return run, nil
}
