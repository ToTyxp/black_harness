package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) roundRequest(repo, runID, sliceID string) (RoundRequest, error) {
	if err := validateSliceIDs(runID, sliceID); err != nil {
		return RoundRequest{}, err
	}
	repo, state, err := e.repository(repo)
	if err != nil {
		return RoundRequest{}, err
	}
	return RoundRequest{Repo: repo, State: state, RunID: runID, SID: sliceID, MaxAttempts: vocab.IntegerOf(worktree.DefaultSliceMaxAttempts)}, nil
}

func shouldRetryWork(opts worktree.RunSliceOptions) bool {
	return opts.ContinueTurn && opts.Findings == nil && !opts.FreshSession
}

func (e *WorktreeOccEngine) RunSlice(repo, runID, sliceID string, opts worktree.RunSliceOptions) (map[string]any, error) {
	request, err := e.roundRequest(repo, runID, sliceID)
	if err != nil {
		return nil, err
	}
	request.Model, request.Effort = opts.Model, opts.Effort
	request.AutoStage, request.Continuation = opts.AutoStage, opts.ContinueTurn
	request.WorkRetry = shouldRetryWork(opts)
	request.ExpectRound, request.Note, request.Findings = opts.ExpectRound, opts.Note, opts.Findings
	request.FreshSession, request.RebaseTarget = opts.FreshSession, opts.RebaseTarget
	if opts.MaxAttempts != nil {
		request.MaxAttempts = *opts.MaxAttempts
	}
	return e.Rounds.Run(request)
}

func (e *WorktreeOccEngine) ReverifySlice(repo, runID, sliceID string, opts worktree.ReverifySliceOptions) (map[string]any, error) {
	request, err := e.roundRequest(repo, runID, sliceID)
	if err != nil {
		return nil, err
	}
	request.Reverify = true
	request.AutoStage, request.ExpectRound, request.Note = opts.AutoStage, opts.ExpectRound, opts.Note
	return e.Rounds.Run(request)
}
