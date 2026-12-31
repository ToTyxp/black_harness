package worktree_occ

import (
	"maps"
	"reflect"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func abortReceipt(row map[string]any, ok bool) map[string]any {
	out := maps.Clone(row)
	out["ok"] = ok
	return out
}

func abortReverify(s *State, run, row, attempt map[string]any, reason string) (map[string]any, error) {
	if !leaseFieldEqual(attempt["lease_id"], row["lease_id"]) || !leaseFieldEqual(attempt["generation"], row["generation"]) ||
		leaseHas(attempt, "owner_pid") && attempt["owner_pid"] != row["job_pid"] {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", leaseText(row["slice_id"]))
	}
	stopped := !leaseHas(attempt, "owner_pid") || HostExited(row["job_pid"])
	next := "UNKNOWN"
	if stopped {
		stopAttempt(attempt)
		next = "ABORTED"
	}
	Transition(row, next, reason, nil)
	if _, err := SaveRun(s, run); err != nil {
		return nil, err
	}
	return abortReceipt(row, stopped), nil
}

func finishAbort(s *State, run, item, row map[string]any, reason string) (map[string]any, error) {
	if attempt := Latest(item); attempt != nil && leaseFieldEqual(attempt["lease_id"], row["lease_id"]) {
		stopAttempt(attempt)
	}
	Transition(row, "ABORTED", reason, nil)
	if _, err := SaveRun(s, run); err != nil {
		return nil, err
	}
	return abortReceipt(row, true), nil
}

type stopRequest struct {
	row, binding     map[string]any
	prior            []priorAuthorization
	previouslyUnused bool
}

// beginAbort persists UNKNOWN before returning control to the external pool.
// No policy, run or slice descriptor is held during confirmation.
func beginAbort(repo string, s *State, rid, sid string, opts worktree.AbortLeaseOptions) (map[string]any, *stopRequest, error) {
	locks := s.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		return nil, nil, err
	}
	defer policy()
	release, err := locks.RunLock(rid)
	if err != nil {
		return nil, nil, err
	}
	defer release()
	run, err := s.Run(rid, true)
	if err != nil {
		return nil, nil, err
	}
	settled, unlock, err := RecoverLanding(repo, s, run, locks, sid)
	if err != nil {
		return nil, nil, err
	}
	defer unlock()
	run, item, row, err := LoadOwned(s, rid, sid, opts.LeaseID)
	if err != nil {
		return nil, nil, err
	}
	return fenceAbort(s, run, item, row, opts.Reason, settled)
}

func fenceAbort(s *State, run, item, row map[string]any, reason string, settled bool) (map[string]any, *stopRequest, error) {
	if settled {
		lease, err := Projected(row)
		if err != nil {
			return nil, nil, err
		}
		receipt, err := WaitReceipt(run, lease)
		return receipt, nil, err
	}
	if !openLeaseRow(row) {
		return abortReceipt(row, row["state"] == "ABORTED"), nil, nil
	}
	attempt := Latest(item)
	if attempt["dispatch_kind"] == "reverify" {
		out, err := abortReverify(s, run, row, attempt, reason)
		return out, nil, err
	}
	if row["state"] == "SUBMITTED" || neverDispatched(run, item, row) {
		out, err := finishAbort(s, run, item, row, reason)
		return out, nil, err
	}
	Transition(row, "UNKNOWN", reason, nil)
	if _, err := SaveRun(s, run); err != nil {
		return nil, nil, err
	}
	binding, prior, err := stopBinding(row, attempt)
	if err != nil {
		return nil, nil, err
	}
	unused := len(prior) > 0 && AllAttemptStates(attempt)[leaseText(binding["attempt_id"])] == "unused"
	return nil, &stopRequest{row, binding, prior, unused}, nil
}

func completeAbort(s *State, rid, sid string, opts worktree.AbortLeaseOptions, request *stopRequest, proof runner.StopConfirmation) (map[string]any, error) {
	unlock, err := s.Locks().SliceTransaction(rid, sid, false)
	if err != nil {
		return nil, err
	}
	defer unlock()
	run, item, current, err := LoadOwned(s, rid, sid, opts.LeaseID)
	if err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(current, request.row) {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	if proof.Reason == "not_started" || proof.Unstarted != nil || request.previouslyUnused {
		if settled, err := settleUnstarted(item, current, proof); err != nil || !settled {
			return abortReceipt(current, false), err
		}
	}
	if len(request.prior) == 0 || proof.Reason != "not_started" {
		if err := Bind(current, leaseString(proof.PoolInstanceID), leaseString(proof.ThreadID), leaseString(proof.TurnID)); err != nil {
			return nil, err
		}
	}
	return finishAbort(s, run, item, current, opts.Reason)
}

func (e *WorktreeOccEngine) AbortLease(repo string, opts worktree.AbortLeaseOptions) (map[string]any, error) {
	repo, s, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(opts.Branch)
	if err != nil {
		return nil, err
	}
	rid, sid, err := LocateLease(s, opts.LeaseID, target)
	if err != nil {
		return nil, err
	}
	result, request, err := beginAbort(repo, s, rid, sid, opts)
	if err != nil || request == nil {
		return result, err
	}
	proof := stopProof(opts.ConfirmStopped, request.row, request.binding, request.prior)
	if proof == nil {
		return abortReceipt(request.row, false), nil
	}
	return completeAbort(s, rid, sid, opts, request, *proof)
}
