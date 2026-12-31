package worktree_occ

func (e *WorktreeOccEngine) GC(repo string, apply bool, instanceIDs []string) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	return Collect(repo, state, e.ActiveCOWPaths, apply, instanceIDs)
}
