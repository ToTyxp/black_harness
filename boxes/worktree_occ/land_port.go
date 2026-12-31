package worktree_occ

import "bbx-go/vocab"

func (e *WorktreeOccEngine) LandBatch(repo, runID string, handoff bool) (map[string]any, error) {
	id, err := vocab.ParseRunID(runID, "land")
	if err != nil {
		return nil, err
	}
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	result, err := Land(repo, state, string(id), handoff)
	if err != nil {
		return nil, err
	}
	result["run_id"] = string(id)
	return result, nil
}
