package worktree_occ

func (e *WorktreeOccEngine) RecastSlice(repo, runID, sliceID, reason string) (map[string]any, error) {
	if err := validateSliceIDs(runID, sliceID); err != nil {
		return nil, err
	}
	repo, state, err := e.repository(repo)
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
	target, _ := run["target_ref"].(string)
	if _, err = RequireActiveBranch(state, target, run, nil); err != nil {
		return nil, err
	}
	return Recast(repo, state, run, sliceID, reason, e.Fence)
}
