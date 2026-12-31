package worktree_occ

import (
	"errors"
	"reflect"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func (e *WorktreeOccEngine) EscalateDelegation(repo, branch, reason string, confirm worktree.StopConfirmCallable) (map[string]any, error) {
	return e.revokeDelegation(repo, branch, worktree.DelegationEscalated, reason, confirm)
}

func (e *WorktreeOccEngine) AbortDelegation(repo, branch, reason string, confirm worktree.StopConfirmCallable) (map[string]any, error) {
	return e.revokeDelegation(repo, branch, worktree.DelegationAborted, reason, confirm)
}

func revocationCandidates(state *State, target string) (*worktree.DelegationLease, []worktree.ScopeLease, error) {
	release, err := state.Locks().PolicyLock()
	if err != nil {
		return nil, nil, err
	}
	defer release()
	lease, err := Lookup(state, target)
	if err != nil {
		return nil, nil, err
	}
	if lease.State == worktree.DelegationAbsorbed {
		return lease, nil, nil
	}
	if _, err = RequireActiveBranch(state, target, nil, nil); err != nil {
		return nil, nil, err
	}
	children, err := OpenFor(state, target, nil)
	return lease, children, err
}

func childAlreadyGone(err error) bool {
	var domain *vocab.BbxError
	return errors.As(err, &domain) && (domain.Code == "LEASE_MISMATCH" || domain.Code == "LEASE_NOT_FOUND")
}

// Never wait for a worker under a policy lock. After the aborts, acquire the
// branch policy again and resolve the current lease and outstanding children.
func (e *WorktreeOccEngine) revokeDelegation(repo, branch string, outcome worktree.DelegationState, reason string, confirm worktree.StopConfirmCallable) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return nil, err
	}
	lease, children, err := revocationCandidates(state, target)
	if err != nil {
		return nil, err
	}
	if lease.State == worktree.DelegationAbsorbed {
		return delegationResponse(*lease)
	}
	for _, child := range children {
		_, err = e.AbortLease(repo, worktree.AbortLeaseOptions{Branch: branch, LeaseID: child.LeaseID, Reason: reason, ConfirmStopped: confirm})
		if err != nil && !childAlreadyGone(err) {
			return nil, err
		}
	}
	return finishRevocation(repo, state, target, lease.DelegationID, outcome, reason)
}

func finishRevocation(repo string, state *State, target, id string, outcome worktree.DelegationState, reason string) (map[string]any, error) {
	release, err := BranchPolicy(repo, state, target, "")
	if err != nil {
		return nil, err
	}
	defer release()
	current, err := ReadDelegation(state, id)
	if err != nil {
		return nil, err
	}
	if current.State == worktree.DelegationAbsorbed {
		return delegationResponse(current)
	}
	return revokeActive(repo, state, target, current, outcome, reason)
}

func revokeActive(repo string, state *State, target string, current worktree.DelegationLease, outcome worktree.DelegationState, reason string) (map[string]any, error) {
	lease, err := RequireActiveBranch(state, target, nil, nil)
	if err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(lease, &current) {
		return nil, vocab.NewError("delegate", "DELEGATION_MISMATCH", target)
	}
	remaining, err := OpenFor(state, target, nil)
	if err != nil {
		return nil, err
	}
	if len(remaining) > 0 {
		return outstandingChildren(target, current, remaining, outcome)
	}
	if err := cancelUnpublished(repo, state, current); err != nil {
		return nil, err
	}
	current.FrozenDraftSHA, current.DirtyPaths = nil, []string{}
	if outcome == worktree.DelegationEscalated {
		current.FrozenDraftSHA, current.DirtyPaths, err = freezeDraft(repo, state, target, current)
		if err != nil {
			return nil, err
		}
	}
	current.Generation++
	current.State, current.Reason, current.UpdatedTS = outcome, reason, leaseTime()
	if err := SaveDelegation(state, current); err != nil {
		return nil, err
	}
	return delegationResponse(current)
}

func outstandingChildren(target string, lease worktree.DelegationLease, children []worktree.ScopeLease, outcome worktree.DelegationState) (map[string]any, error) {
	details, err := RecordMap(lease)
	if err != nil {
		return nil, err
	}
	rows := make([]any, len(children))
	for i, row := range children {
		rows[i], err = RecordMap(row)
		if err != nil {
			return nil, err
		}
	}
	details["open_child_leases"] = rows
	failure := vocab.NewError("delegate", "OPEN_CHILD_LEASES", target)
	if outcome == worktree.DelegationEscalated {
		failure.Details = details
		return nil, failure
	}
	details["ok"], details["code"] = false, failure.Code
	return details, nil
}

// BranchPolicy already finished journals whose compare-and-swap succeeded.
// Remove only unpublished work belonging to this delegation.
func cancelUnpublished(repo string, state *State, lease worktree.DelegationLease) error {
	dir, err := state.Subdir(vocab.MergesSubdir, false)
	if err != nil {
		return err
	}
	paths, err := Scan(dir, ".*.pending", false)
	if err != nil {
		return err
	}
	for _, path := range paths {
		record, err := ReadJSON(path)
		if err != nil {
			return err
		}
		if record["delegation_id"] != lease.DelegationID {
			continue
		}
		if err := cancelPending(repo, path, record); err != nil {
			return err
		}
	}
	return nil
}

func cancelPending(repo, path string, record map[string]any) error {
	dest, _ := record["dest_ref"].(string)
	tip, err := RefOID(repo, dest)
	if err != nil {
		return err
	}
	if tip == record["main_before"] {
		checkout, err := CheckoutForUpdate(repo, dest, true)
		if err != nil {
			return err
		}
		prepared, _ := record["main_after"].(string)
		if err := RestoreCheckout(repo, checkout, dest, tip, prepared); err != nil {
			return err
		}
	}
	return DiscardPending(repo, path, record)
}

func freezeDraft(repo string, state *State, target string, lease worktree.DelegationLease) (*string, []string, error) {
	checkout, err := RegisteredChild(repo, state, target)
	if err != nil {
		return nil, nil, err
	}
	if checkout == "" {
		return nil, nil, vocab.NewError("delegate", "CHILD_WORKTREE_REQUIRED", target)
	}
	return pinDraft(repo, checkout, target, lease)
}

func pinDraft(repo, checkout, target string, lease worktree.DelegationLease) (*string, []string, error) {
	tip, err := Head(checkout)
	if err != nil {
		return nil, nil, err
	}
	dirty, err := delegationDirty(checkout, tip)
	if err != nil {
		return nil, nil, err
	}
	dirty = append([]string{}, dirty...)
	if tip == lease.BaseSHA {
		return nil, dirty, nil
	}
	ref := DraftRef(lease)
	prior, err := RefOID(repo, ref)
	if err != nil {
		return nil, nil, err
	}
	if prior == "" {
		_, err = Git(repo, "update-ref", "--no-deref", ref, tip, strings.Repeat("0", len(tip)))
		if err != nil {
			return nil, nil, err
		}
	} else if prior != tip {
		return nil, nil, vocab.NewError("delegate", "DRAFT_MISMATCH", target)
	}
	return &tip, dirty, nil
}
