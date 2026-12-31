package worktree_occ

import (
	"math"
	"slices"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

const leasePollInterval = 100 * time.Millisecond

type leaseWait struct {
	state        *State
	repo, target string
	wanted       []string
}

func (w leaseWait) claim(run map[string]any, selected map[string]bool, persist bool) (*worktree.ScopeLease, error) {
	return claimReceipt(w.state, run, w.wanted, selected, persist)
}

func (w leaseWait) recover(runID string) error {
	locks := w.state.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		return err
	}
	defer policy()
	release, err := locks.RunLock(runID)
	if err != nil {
		return err
	}
	defer release()
	run, err := w.state.Run(runID, true)
	if err != nil {
		return err
	}
	_, unlock, err := RecoverLanding(w.repo, w.state, run, locks, "")
	if err != nil {
		return err
	}
	unlock()
	return nil
}

// A claim or submission may win the race after selection. Return no result
// to rescan under the original deadline, outside the slice transaction.
func (w leaseWait) observe(lease worktree.ScopeLease, delegated bool) (map[string]any, error) {
	release, err := w.state.Locks().SliceTransaction(lease.RunID, lease.SliceID, false)
	if err != nil {
		return nil, err
	}
	defer release()
	run, _, row, err := LoadOwned(w.state, lease.RunID, lease.SliceID, lease.LeaseID)
	if err != nil {
		return nil, err
	}
	if !delegated {
		current, err := Instance(w.state, w.target)
		if err != nil {
			return nil, err
		}
		if current != lease.InstanceID {
			return nil, vocab.NewError("lease", "BRANCH_INSTANCE_MISMATCH", w.target)
		}
	}
	switch row["state"] {
	case "ACTIVE", "UNKNOWN":
		observed, err := Projected(row)
		if err != nil || observed.State == worktree.LeaseActive {
			return nil, err
		}
		return WaitReceipt(run, observed)
	case "SUBMITTED":
		return nil, nil
	}
	selected, err := w.claim(run, map[string]bool{lease.SliceID: true}, true)
	if err != nil || selected == nil {
		return nil, err
	}
	return WaitReceipt(run, *selected)
}

func (w leaseWait) selection() (string, bool, []worktree.ScopeLease, error) {
	delegation, err := RequireActiveBranch(w.state, w.target, nil, nil)
	if err != nil {
		return "", false, nil, err
	}
	var instance string
	if delegation != nil {
		instance = delegation.ChildInstanceID
	} else {
		instance, err = Instance(w.state, w.target)
		if err != nil {
			return "", false, nil, err
		}
	}
	journals, found, err := PendingLeases(w.state, w.target, instance, w.wanted)
	if err != nil {
		return "", false, nil, err
	}
	for _, id := range w.wanted {
		if !slices.ContainsFunc(found, func(row worktree.ScopeLease) bool { return row.LeaseID == id }) {
			return "", false, nil, vocab.NewError("lease", "LEASE_NOT_FOUND", "")
		}
	}
	// Check all losses before an earlier receipt can mask a dead camp.
	for i, row := range found {
		if row.State == worktree.LeaseUnknown {
			found[i], err = parkLost(w.state, row)
			if err != nil {
				return "", false, nil, err
			}
		}
	}
	if len(journals) > 0 {
		return journals[0], false, nil, nil
	}
	return "", delegation != nil, found, nil
}

func (w leaseWait) poll(start time.Time, timeout float64) (map[string]any, error) {
	expired := time.Since(start).Seconds() >= timeout
	journal, delegated, found, err := w.selection()
	if err != nil {
		return nil, err
	}
	if journal != "" {
		return nil, w.recover(journal)
	}
	pending := make([]string, 0, len(found))
	for _, row := range found {
		switch row.State {
		case worktree.LeaseActive:
			pending = append(pending, row.LeaseID)
		case worktree.LeaseSubmitted:
			return Absorb(w.repo, w.state, row, w.claim)
		default:
			return w.observe(row, delegated)
		}
	}
	if expired || len(pending) == 0 {
		return map[string]any{"ok": true, "timed_out": len(pending) > 0, "pending": pending}, nil
	}
	remaining := timeout - time.Since(start).Seconds()
	if remaining > 0 {
		time.Sleep(time.Duration(min(remaining, leasePollInterval.Seconds()) * float64(time.Second)))
	}
	return nil, nil
}

func (e *WorktreeOccEngine) WaitAny(repo string, opts worktree.WaitAnyOptions) (map[string]any, error) {
	repo, s, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(opts.Branch)
	if err != nil {
		return nil, err
	}
	timeout := worktree.DefaultWaitTimeoutSec
	if opts.TimeoutSec != nil {
		timeout = *opts.TimeoutSec
	}
	if timeout < 0 || math.IsNaN(timeout) || math.IsInf(timeout, 0) {
		return nil, vocab.NewError("lease", "BAD_WAIT_TIMEOUT", "")
	}
	w := leaseWait{state: s, repo: repo, target: target, wanted: opts.LeaseIDs}
	start := time.Now()
	for {
		out, err := w.poll(start, timeout)
		if err != nil || out != nil {
			return out, err
		}
	}
}
