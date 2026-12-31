package worktree_occ

import (
	"os"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) OpenLeases(repo, branch string) ([]worktree.ScopeLease, error) {
	_, s, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return nil, err
	}
	return OpenFor(s, target, nil)
}

type dispatchLease struct {
	state          *State
	run, item, row map[string]any
}

func (e *WorktreeOccEngine) lockLease(repo, id string) (dispatchLease, func(), error) {
	_, s, err := e.repository(repo)
	if err != nil {
		return dispatchLease{}, nil, err
	}
	runID, sid, err := LocateLease(s, id, "")
	if err != nil {
		return dispatchLease{}, nil, err
	}
	release, err := s.Locks().SliceTransaction(runID, sid, false)
	if err != nil {
		return dispatchLease{}, nil, err
	}
	run, item, row, err := LoadOwned(s, runID, sid, id)
	if err != nil {
		release()
		return dispatchLease{}, nil, err
	}
	return dispatchLease{s, run, item, row}, release, nil
}

func leaseString(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func hasContextRounds(attempt map[string]any) bool {
	count, _ := attempt["context_rounds"].(int)
	return count != 0
}

func latestAuthorization(attempt map[string]any, id string) bool {
	if len(leaseObject(attempt["attempt_states"])) == 0 {
		return false
	}
	ordered, err := Authorizations(attempt)
	return err == nil && len(ordered) > 0 && ordered[len(ordered)-1] == id && AllAttemptStates(attempt)[id] == "authorized"
}

func sameSession(requested *string, recorded any) bool {
	return requested == nil && recorded == nil || requested != nil && recorded == *requested
}

func canDispatchWorker(request runner.TurnRequest, row, attempt map[string]any) bool {
	if request.Generation == nil || request.Budget == nil || row["state"] != "ACTIVE" || row["generation"] != *request.Generation ||
		attempt["owner_pid"] != os.Getpid() || !leaseFieldEqual(row["attempt_id"], leaseObject(attempt["budget"])["attempt_id"]) ||
		!latestAuthorization(attempt, request.Budget.AttemptID) {
		return false
	}
	return !hasContextRounds(attempt) || leaseText(row["pool_instance_id"]) != "" &&
		leaseString(request.ExpectedPoolInstanceID) == row["pool_instance_id"] && sameSession(request.SessionID, row["thread_id"])
}

func (e *WorktreeOccEngine) WorkerRequestID(request runner.TurnRequest) (string, error) {
	owned, release, err := e.lockLease(request.Repo, leaseString(request.LeaseID))
	if err != nil {
		return "", err
	}
	defer release()
	if !canDispatchWorker(request, owned.row, Latest(owned.item)) {
		return "", vocab.NewError("lease", "LEASE_MISMATCH", leaseText(owned.row["slice_id"]))
	}
	return leaseText(owned.row["request_id"]), nil
}

func authorizedBinding(attempt map[string]any, attemptID string, turnID *string) bool {
	if attemptID == "" {
		return !hasContextRounds(attempt)
	}
	if !latestAuthorization(attempt, attemptID) {
		return false
	}
	for _, prior := range leaseObject(attempt["prior_turn_ids"]) {
		if prior == nil && turnID == nil || turnID != nil && prior == *turnID {
			return false
		}
	}
	return true
}

func lateBinding(binding runner.PoolBinding, row, attempt map[string]any, attemptID string) bool {
	return row["state"] == "UNKNOWN" && leaseString(binding.ThreadID) != "" && leaseString(binding.TurnID) != "" &&
		attempt["state"] == "started" && attempt["owner_pid"] == os.Getpid() && attempt["lease_id"] == binding.LeaseID &&
		attempt["generation"] == binding.Generation && leaseFieldEqual(leaseObject(attempt["budget"])["attempt_id"], row["attempt_id"]) &&
		AllAttemptStates(attempt)[attemptID] == "authorized"
}

// BindLease preserves a late pool acknowledgement only for the exact attempt
// whose dispatch was already authorized when an abort marked its lease unknown.
func (e *WorktreeOccEngine) BindLease(repo string, binding runner.PoolBinding, attemptID string) error {
	owned, release, err := e.lockLease(repo, binding.LeaseID)
	if err != nil {
		return err
	}
	defer release()
	row, attempt := owned.row, Latest(owned.item)
	if !authorizedBinding(attempt, attemptID, binding.TurnID) ||
		row["generation"] != binding.Generation || binding.PoolInstanceID == "" {
		return vocab.NewError("lease", "LEASE_MISMATCH", leaseText(row["slice_id"]))
	}
	if !lateBinding(binding, row, attempt, attemptID) {
		observed, err := Projected(row)
		if err != nil {
			return err
		}
		if observed.State != worktree.LeaseActive {
			return vocab.NewError("lease", "LEASE_MISMATCH", leaseText(row["slice_id"]))
		}
	}
	if err := Bind(row, binding.PoolInstanceID, leaseString(binding.ThreadID), leaseString(binding.TurnID)); err != nil {
		return err
	}
	_, err = SaveRun(owned.state, owned.run)
	return err
}
