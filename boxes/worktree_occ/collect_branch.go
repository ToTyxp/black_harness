package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func registrationConflict(target string) error {
	return vocab.NewError("delegate", "DELEGATION_MISMATCH", target)
}

// RecoverOpen rolls back only an unpublished registration under the policy lock.
// A permanent delegation can outlive an already cleaned child.
func RecoverOpen(repo string, state *State, pending string) error {
	record, err := ReadJSON(pending)
	if err != nil || record == nil {
		return err
	}
	lease, err := DecodeDelegation(record)
	if err != nil {
		return err
	}
	target, err := ChildRef(lease.ChildBranch)
	if err != nil {
		return err
	}
	instance, err := InstancePath(state, target, false)
	if err != nil {
		return err
	}
	expected := strings.TrimSuffix(instance, filepath.Ext(instance)) + ".pending"
	if vocab.IsOrdinaryBranch(target) || pending != expected || lease.State != "ACTIVE" || !strings.HasPrefix(lease.ChildBranch, lease.ParentBranch+vocab.DelegationBranchSep) {
		return registrationConflict(target)
	}
	path, err := DelegationPath(state, lease.DelegationID, false)
	if err != nil {
		return err
	}
	stored, err := ReadJSON(path)
	if err != nil {
		return err
	}
	_, statErr := os.Stat(instance)
	if statErr != nil && !os.IsNotExist(statErr) {
		return statErr
	}
	published := statErr == nil
	if stored != nil && !reflect.DeepEqual(stored, record) {
		current, err := DecodeDelegation(stored)
		if err != nil {
			return err
		}
		if current.ChildInstanceID != lease.ChildInstanceID || current.DelegationID != lease.DelegationID || (current.State == "ACTIVE" && !published) {
			return registrationConflict(target)
		}
	} else if !published {
		if err := undoRegistration(repo, state, target, lease.BaseSHA); err != nil {
			return err
		}
		if stored != nil {
			if err := removeJournalMarker(path); err != nil {
				return err
			}
		}
	}
	return removeJournalMarker(pending)
}

func undoRegistration(repo string, state *State, target, base string) error {
	tip, err := RefOID(repo, target)
	if err != nil || tip == "" {
		return err
	}
	if tip != base {
		return vocab.NewError("delegate", "BRANCH_CAS_FAILED", target)
	}
	return CleanupChild(repo, state, target, tip)
}

func recoverRegistrations(repo string, state *State, inventory map[string]any) error {
	dir, err := state.Subdir(vocab.DelegationBranchesSubdir, false)
	if err != nil {
		return err
	}
	paths, err := Scan(dir, "*.pending", false)
	if err != nil {
		return err
	}
	for _, path := range paths {
		release, err := state.Locks().PolicyLock()
		if err != nil {
			return err
		}
		err = RecoverOpen(repo, state, path)
		release()
		if err != nil {
			warnings, _ := inventory["warnings"].([]any)
			inventory["warnings"] = append(warnings, map[string]any{"path": path, "detail": err.Error()})
		}
	}
	_, err = EffectiveDelegations(state)
	return err
}

type keepDelegationFunc func(worktree.DelegationLease, bool) (bool, error)

func hasLinkedCheckout(repo, target string) (bool, error) {
	trees, err := Worktrees(repo)
	for _, entry := range trees {
		if entry.Branch == target {
			return true, nil
		}
	}
	return false, err
}

func branchReclaimable(repo string, state *State, snap worktree.BranchInstanceSnapshot, keep keepDelegationFunc, recheck bool) (bool, error) {
	target := string(snap.TargetRef)
	tip, err := RefOID(repo, target)
	if err != nil || tip != "" {
		return false, err
	}
	linked, err := hasLinkedCheckout(repo, target)
	if err != nil || linked {
		return false, err
	}
	leases, err := OpenFor(state, target, nil)
	if err != nil || len(leases) > 0 {
		return false, err
	}
	if snap.Contract.DelegationID != nil {
		d, err := ForChild(state, snap)
		if err != nil {
			return false, err
		}
		reserved, err := keep(d, recheck)
		return !reserved && err == nil, err
	}
	scopes, err := ActiveScopes(state, target)
	return len(scopes) == 0 && err == nil, err
}

func collectOrphan(repo string, state *State, snap worktree.BranchInstanceSnapshot, keep keepDelegationFunc) (bool, error) {
	release, err := state.Locks().PolicyLock()
	if err != nil {
		return false, err
	}
	defer release()
	target := string(snap.TargetRef)
	current, err := LoadBranchSnapshot(state, target)
	if err != nil || !reflect.DeepEqual(current, &snap) {
		return false, err
	}
	ok, err := branchReclaimable(repo, state, snap, keep, true)
	if err != nil || !ok {
		return false, err
	}
	err = DeleteBranchSnapshot(state, target)
	return err == nil, err
}

// CollectBranchSnapshots describes the scan, then proves identity and ownership
// again under the policy lock before removing a snapshot.
func CollectBranchSnapshots(repo string, state *State, inventory map[string]any, apply bool, keepDelegation func(worktree.DelegationLease, bool) (bool, error), pendingTargets map[string]bool) error {
	if apply {
		if err := recoverRegistrations(repo, state, inventory); err != nil {
			return err
		}
	}
	branches, err := BranchSnapshots(state)
	if err != nil {
		return err
	}
	for _, snap := range branches {
		target := string(snap.TargetRef)
		if pendingTargets[target] {
			continue
		}
		ok, err := branchReclaimable(repo, state, snap, keepDelegation, false)
		if err != nil {
			return err
		}
		reports, _ := inventory["branches"].([]any)
		inventory["branches"] = append(reports, map[string]any{"target_ref": target, "instance_id": snap.InstanceID, "reclaimable": ok})
		if apply && ok {
			deleted, err := collectOrphan(repo, state, snap, keepDelegation)
			if err != nil {
				return err
			}
			if deleted {
				removed, _ := inventory["removed_branches"].([]string)
				inventory["removed_branches"] = append(removed, target)
			}
		}
	}
	return nil
}
