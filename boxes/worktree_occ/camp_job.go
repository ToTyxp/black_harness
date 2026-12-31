package worktree_occ

import (
	"errors"
	"os"
	"time"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type campJob struct {
	request   RoundRequest
	attemptID string
	inline    bool
}

func optionalJobString(v any) *string {
	if text, ok := v.(string); ok {
		return &text
	}
	return nil
}

// Freeze only the identifiers and budget needed by the child round. The live
// run and reservation maps remain in the authorizing transaction.
func freezeJob(repo string, state *State, run, item map[string]any) (campJob, error) {
	budget := leaseObject(item["reservation"])
	leaseID := leaseText(leaseObject(item["lease"])["lease_id"])
	count, ok := jsonstrict.IntegerValue(budget["max_attempts"])
	if !ok {
		return campJob{}, vocab.NewError("state", "BAD_STATE_RECORD", "reservation.max_attempts")
	}
	request := RoundRequest{Repo: repo, State: state, RunID: leaseText(run["run_id"]), SID: leaseText(item["slice_id"]),
		LeaseID: &leaseID, Model: optionalJobString(budget["frozen_model"]), Effort: optionalJobString(item["reserved_effort"]), MaxAttempts: count}
	return campJob{request, leaseText(budget["attempt_id"]), leaseHas(leaseObject(item["spec"]), "edits")}, nil
}

func claimJob(repo string, s *State, id string, generation int) (campJob, error) {
	rid, sid, err := LocateLease(s, id, "")
	if err != nil {
		return campJob{}, err
	}
	unlock, err := s.Locks().SliceTransaction(rid, sid, false)
	if err != nil {
		return campJob{}, err
	}
	defer unlock()
	run, item, row, err := LoadOwned(s, rid, sid, id)
	if err != nil {
		return campJob{}, err
	}
	if !leaseHas(run, "request") || !leaseHas(item, "reservation") || row["state"] != "ACTIVE" || item["claimed"] == true || row["generation"] != generation {
		return campJob{}, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	job, err := freezeJob(repo, s, run, item)
	if err != nil {
		return campJob{}, err
	}
	item["claimed"], row["job_pid"] = true, os.Getpid()
	if _, err := SaveRun(s, run); err != nil {
		return campJob{}, err
	}
	return job, nil
}

func (j campJob) finishFailure(events *worktree.WorkerEvents, started time.Time, reason string) error {
	if j.inline || events == nil || events.Finish == nil {
		return nil
	}
	request := j.request
	run, err := request.State.Run(request.RunID, true)
	if err != nil {
		return err
	}
	attempt := Latest(leaseObject(leaseObject(run["slices"])[request.SID]))
	key := j.attemptID
	if attempt["lease_id"] == *request.LeaseID && len(leaseObject(attempt["attempt_states"])) != 0 {
		ordered, err := Authorizations(attempt)
		if err != nil {
			return err
		}
		key = ordered[len(ordered)-1]
	}
	_, err = events.Finish(request.Repo, runner.TurnResult{ExitCode: 1, Reason: reason}, leaseTime()-time.Since(started).Seconds(), &key)
	return err
}

func (j campJob) execute(dispatch func(RoundRequest) (map[string]any, error), events *worktree.WorkerEvents) (out map[string]any, err error) {
	reason := "JOB_INTERRUPTED"
	r := j.request
	defer func() {
		if releaseErr := releaseJob(r.State, r.RunID, r.SID, *r.LeaseID, reason); releaseErr != nil {
			out, err = nil, errors.Join(err, releaseErr)
		}
	}()
	started := time.Now()
	result, err := dispatch(r)
	if err != nil {
		var cause *vocab.BbxError
		if errors.As(err, &cause) {
			reason = cause.Code
		}
		if finishErr := j.finishFailure(events, started, reason); finishErr != nil {
			return nil, finishErr
		}
		return nil, err
	}
	if events != nil && events.Audit != nil && result["lease_id"] == *r.LeaseID {
		if err := events.Audit(r.Repo, result); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func (e *WorktreeOccEngine) RunJob(repo, id string, generation int) (map[string]any, error) {
	if blankLeaseField(id) || generation < 1 {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", "")
	}
	repo, s, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	job, err := claimJob(repo, s, id, generation)
	if err != nil {
		return nil, err
	}
	return job.execute(e.Rounds.Run, e.Rounds.workerEvents)
}
