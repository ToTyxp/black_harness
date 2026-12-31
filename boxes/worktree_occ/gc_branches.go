package worktree_occ

import (
	"errors"
	"os"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func gcPendingTargets(repo string, s *State, apply bool) (map[string]bool, error) {
	dir, err := s.Subdir(vocab.MergesSubdir, false)
	if err != nil {
		return nil, err
	}
	pending, err := Scan(dir, ".*.pending", false)
	if err != nil {
		return nil, err
	}
	if apply && len(pending) > 0 {
		unlock, err := s.Locks().PolicyLock()
		if err != nil {
			return nil, err
		}
		defer unlock()
	}
	targets := map[string]bool{}
	for _, path := range pending {
		record, err := gcReadPending(path)
		if err != nil {
			return nil, err
		}
		if len(record) == 0 {
			continue
		}
		dest, _ := record["dest_ref"].(string)
		if dest == "" {
			dest = vocab.MainRef
		}
		target, _ := record["target_ref"].(string)
		if apply {
			for _, field := range []string{"main_before", "main_after", "verified_sha"} {
				oid, _ := record[field].(string)
				if target == "" || !vocab.CommitOIDRE.MatchString(oid) {
					return nil, vocab.NewError("gc", "MERGE_RECORD_CONFLICT", path)
				}
			}
			tip, err := RefOID(repo, dest)
			if err != nil {
				return nil, err
			}
			stale, err := DiscardStale(repo, path, record, tip)
			if err != nil {
				return nil, err
			}
			if stale {
				continue
			}
		}
		targets[target] = true
		targets[dest] = true
	}
	return targets, nil
}

func gcPendingRegistration(state *State) (string, error) {
	dir, err := state.Subdir(vocab.DelegationBranchesSubdir, false)
	if err != nil {
		return "", err
	}
	paths, err := Scan(dir, "*.pending", false)
	if err != nil {
		return "", err
	}
	for _, path := range paths {
		row, err := ReadJSON(path)
		if err != nil {
			return "", err
		}
		if len(row) == 0 {
			continue
		}
		id, _ := row["delegation_id"].(string)
		lease, err := DelegationPath(state, id, false)
		if err != nil {
			return "", err
		}
		if _, err = os.Stat(lease); !errors.Is(err, os.ErrNotExist) {
			return path, err
		}
	}
	return "", nil
}

func gcActive(repo string, s *State) (map[string]bool, error) {
	runs, err := gcRuns(s)
	if err != nil {
		return nil, err
	}
	busy, _, err := scanGCLocks(s, runs)
	if err != nil {
		return nil, err
	}
	view, err := gcOwners(repo, s, runs, busy)
	return view.active, err
}

func gcKeepBranch(repo string, state *State) func(worktree.DelegationLease, bool) (bool, error) {
	var discovered map[string]bool
	return func(lease worktree.DelegationLease, recheck bool) (bool, error) {
		if lease.State != worktree.DelegationEscalated || lease.TakeoverOID != nil && *lease.TakeoverOID != "" {
			return gcKeepDelegation(lease, nil), nil
		}
		active := discovered
		if active == nil || recheck {
			var err error
			active, err = gcActive(repo, state)
			if err != nil {
				return false, err
			}
			if !recheck {
				discovered = active
			}
		}
		return gcKeepDelegation(lease, active), nil
	}
}

func (out gcReport) collectBranches(repo string, s *State, apply bool) error {
	targets, err := gcPendingTargets(repo, s, apply)
	if err != nil {
		return err
	}
	if apply {
		path, err := gcPendingRegistration(s)
		if err != nil {
			return err
		}
		if path != "" {
			out.add("warnings", map[string]any{"path": path, "detail": "Pending delegation registration"})
			return nil
		}
	}
	return CollectBranchSnapshots(repo, s, out, apply, gcKeepBranch(repo, s), targets)
}
