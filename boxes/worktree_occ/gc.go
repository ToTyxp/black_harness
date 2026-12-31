package worktree_occ

import (
	"errors"
	"maps"
	"path/filepath"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

// Collect operates on an already bound repository. Preview probes existing
// locks only. A targeted pass never reclaims unrelated refs or host caches.
func Collect(repo string, s *State, activeCOWPaths func() ([]string, error), apply bool, instanceIDs []string) (map[string]any, error) {
	out := newGCReport()
	_, e1 := Directory(s.Root, false)
	_, e2 := Directory(s.WorkspaceRoot, false)
	if err := errors.Join(e1, e2); err != nil {
		return nil, err
	}
	if apply && len(instanceIDs) == 0 {
		if err := out.collectBranches(repo, s, true); err != nil {
			return nil, err
		}
	}
	done, err := out.collectRepository(repo, s, apply, instanceIDs)
	if err != nil {
		return nil, err
	}
	if done && len(instanceIDs) == 0 {
		if err := out.collectCows(s.ConfigDir, activeCOWPaths, apply); err != nil {
			return nil, err
		}
		if err := out.collectConsults(apply); err != nil {
			return nil, err
		}
		if err := out.collectCold("bbx-guard", "bbx-merge-probe-", "probes", probeRetention, nil, apply); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (out gcReport) collectRepository(repo string, s *State, apply bool, ids []string) (bool, error) {
	locks := s.Locks()
	var release func()
	if apply {
		unlock, err := locks.PolicyLock()
		if err != nil {
			return false, err
		}
		defer unlock()
	} else {
		f, status, err := atomicio.TryLockExisting(filepath.Join(s.Root, vocab.PolicyLockFile))
		if err != nil {
			return false, err
		}
		if status == "busy" {
			out.add("warnings", map[string]any{"detail": "Policy lock busy"})
			return false, nil
		}
		if f != nil {
			release = func() { f.Close() }
		}
	}
	runs, err := gcRuns(s)
	if err != nil {
		if release != nil {
			release()
		}
		return false, err
	}
	busy, files, err := scanGCLocks(s, runs)
	if release != nil {
		release()
	}
	if err != nil {
		return false, err
	}
	if !apply && len(ids) == 0 {
		if err := out.collectBranches(repo, s, false); err != nil {
			return false, err
		}
	}
	v, err := gcOwners(repo, s, runs, busy)
	if err != nil {
		return false, err
	}
	p, err := v.gcPlan(runs, ids)
	if err != nil {
		return false, err
	}
	out.inspectInterrupted(repo, runs, p)
	return true, out.collectInventory(repo, s, locks, v, p, runs, files, apply)
}

func gcDeputyRefs(repo string, deputies map[string]bool) (map[string]bool, error) {
	reserved := map[string]bool{}
	for _, ref := range slices.Sorted(maps.Keys(deputies)) {
		oid, err := RefOID(repo, ref)
		if err != nil {
			return nil, err
		}
		reserved[oid] = true
	}
	return reserved, nil
}

func (out gcReport) collectInventory(repo string, s *State, locks *Locks, v gcOwnership, p gcPlan, runs []map[string]any, files []gcLock, apply bool) error {
	targeted := len(p.selected) > 0
	trees, e1 := Worktrees(repo)
	deputies := v.unbound(trees)
	reserved, e2 := gcDeputyRefs(repo, deputies)
	if err := errors.Join(e1, e2, p.recheck(repo, s, v)); err != nil {
		return err
	}
	if err := out.collectRecasts(s, runs, p, v, apply); err != nil {
		return err
	}
	if err := out.collectRefs(repo, p.owners, p.selected, reserved, apply); err != nil {
		return err
	}
	if !targeted {
		sealed := p.sealed(v)
		out["sealed_instances"] = append([]string{}, slices.Sorted(maps.Keys(sealed))...)
		out["historical_worktrees"] = append([]string{}, v.history(s, runs)...)
		if err := out.collectChildren(repo, s, v, deputies, trees, apply); err != nil {
			return err
		}
		if err := out.collectCold(worktree.ReviewArchiveDir, "inst_", "reviews", archiveRetention, sealed, apply); err != nil {
			return err
		}
		if apply {
			if err := gcArchiveRuns(s, locks, p.archiveEligible(out, sealed)); err != nil {
				return err
			}
			if err := gcArchiveDelegations(s, v, sealed); err != nil {
				return err
			}
		}
	}
	if err := out.collectLocks(files, p.known, p.settled, targeted, apply); err != nil {
		return err
	}
	if err := out.collectIndexes(s, runs, p.settled, targeted, apply); err != nil {
		return err
	}
	return out.collectDirectories(s, p.known, p.settled, p.selected, v.active, apply)
}
