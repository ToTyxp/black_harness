package worktree_occ

import (
	"os"
	"reflect"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

const hostStartFailed = "JOB_HOST_START_FAILED"

type campAction struct {
	jobPID  int
	failure string
	start   bool
}

func validHandoff(pid *int, failure *string) bool {
	return failure == nil && pid != nil && IsValidPID(*pid) || pid == nil && failure != nil && *failure == hostStartFailed
}

func (e *WorktreeOccEngine) HandoffCamp(repo string, receipt worktree.SubmitResult, jobPID *int, failure *string) error {
	if !validHandoff(jobPID, failure) {
		return invalidReceipt("")
	}
	_, s, err := e.repository(repo)
	if err != nil {
		return err
	}
	action := campAction{failure: leaseString(failure)}
	if jobPID != nil {
		action.jobPID = *jobPID
	}
	_, _, err = campTransaction(s, receipt, action)
	return err
}

func campAdmission(s *State, run map[string]any, receipt worktree.SubmitResult, action campAction) error {
	replayed, err := replayReceipt(run, receipt.RequestID)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(replayed.Tickets, receipt.Tickets) {
		return invalidReceipt("")
	}
	if action.failure == "" {
		target := leaseText(run["target_ref"])
		if _, err := CheckInstance(s, target, leaseText(run["instance_id"])); err != nil {
			return err
		}
		if _, err := RequireActiveBranch(s, target, run, nil); err != nil {
			return err
		}
	}
	if run["camp_started"] == true || action.start && run["camp_pid"] != os.Getpid() {
		return vocab.NewError("lease", "LEASE_MISMATCH", receipt.RunID)
	}
	return nil
}

// campTransaction holds all ticket locks until the complete snapshot is
// published. A rejected ticket cannot expose partial claims or refunds.
func campTransaction(s *State, receipt worktree.SubmitResult, action campAction) (map[string]any, []map[string]any, error) {
	if receipt.Replayed {
		return nil, nil, invalidReceipt("")
	}
	if _, err := vocab.ParseRunID(receipt.RunID, ""); err != nil {
		return nil, nil, err
	}
	locks := s.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		return nil, nil, err
	}
	defer policy()
	release, err := locks.RunLock(receipt.RunID)
	if err != nil {
		return nil, nil, err
	}
	defer release()
	run, err := s.Run(receipt.RunID, true)
	if err != nil {
		return nil, nil, err
	}
	if err := campAdmission(s, run, receipt, action); err != nil {
		return nil, nil, err
	}
	eligible := make([]map[string]any, 0, len(receipt.Tickets))
	for _, ticket := range receipt.Tickets {
		unlock, err := locks.SliceLock(receipt.RunID, ticket.SliceID, false)
		if err != nil {
			return nil, nil, err
		}
		defer unlock()
		item := leaseObject(leaseObject(run["slices"])[ticket.SliceID])
		use, err := campTicket(s, run, item, ticket, action)
		if err != nil {
			return nil, nil, err
		}
		if use {
			eligible = append(eligible, item)
		}
	}
	if action.start {
		run["camp_started"] = true
	} else if action.failure == "" {
		run["camp_pid"] = action.jobPID
	}
	if _, err := SaveRun(s, run); err != nil {
		return nil, nil, err
	}
	return run, eligible, nil
}

func campTicket(s *State, run, item map[string]any, ticket worktree.LeaseTicket, action campAction) (bool, error) {
	sid := ticket.SliceID
	row := leaseObject(item["lease"])
	if row == nil {
		return false, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	if _, err := RequireOwner(run, item, ticket.LeaseID, leaseText(row["state"])); err != nil {
		return false, err
	}
	if row["state"] == "ABORTED" {
		return false, nil
	}
	if action.start && row["state"] == "UNKNOWN" {
		item["host_released"] = true
		return false, nil
	}
	rounds := leaseList(item["rounds"])
	if row["state"] != "ACTIVE" || !leaseHas(item, "reservation") || len(rounds) != 0 && action.failure == "" {
		return false, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	if action.failure == "" {
		if _, err := RequireActiveBranch(s, leaseText(run["target_ref"]), run, leaseScope(row["write_scope"])); err != nil {
			return false, err
		}
	}
	switch {
	case action.start:
		if item["claimed"] != true || row["job_pid"] != os.Getpid() {
			return false, vocab.NewError("lease", "LEASE_MISMATCH", sid)
		}
	case action.failure != "":
		if item["claimed"] == true && run["camp_pid"] != row["job_pid"] {
			return false, vocab.NewError("lease", "LEASE_MISMATCH", sid)
		}
		Transition(row, "ESCALATED", action.failure, nil)
		used := 0
		for _, round := range rounds {
			used += Charged(leaseObject(round))
		}
		item["host_released"], item["attempts_used"] = true, used
	default:
		if item["claimed"] == true {
			return false, vocab.NewError("lease", "LEASE_MISMATCH", sid)
		}
		item["claimed"], item["host_released"], row["job_pid"] = true, false, action.jobPID
	}
	return true, nil
}
