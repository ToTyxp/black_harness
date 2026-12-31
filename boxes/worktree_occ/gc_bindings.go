package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func gcArchiveDelegations(s *State, v gcOwnership, sealed map[string]bool) error {
	root, err := s.Subdir(vocab.DelegationsSubdir, false)
	if err != nil {
		return err
	}
	settled := map[string]bool{}
	for _, lease := range v.delegations {
		if lease.State == worktree.DelegationActive || !sealed[lease.ParentInstanceID] || !sealed[lease.ChildInstanceID] {
			continue
		}
		key := lease.DelegationID
		path, err := DelegationPath(s, key, false)
		if err != nil {
			return err
		}
		if filepath.Dir(path) == root {
			if err := gcMoveCold(s, vocab.DelegationsSubdir, key); err != nil {
				return err
			}
		}
		settled[key] = true
	}
	return gcArchiveBindings(s, v.snapshots, settled)
}

// Preserve the canonical record and mark this particular immutable inode as
// archived. Replacing a branch must not mark its new registration as sealed.
func gcArchiveBindings(s *State, snapshots []worktree.BranchInstanceSnapshot, settled map[string]bool) error {
	kind := vocab.DelegationBranchesSubdir
	root, e1 := s.Subdir(kind, false)
	cold, e2 := s.Archive(kind, false)
	if err := errors.Join(e1, e2); err != nil {
		return err
	}
	paths, err := Scan(cold, "*.json", false)
	if err != nil {
		return err
	}
	for _, archived := range paths {
		current := filepath.Join(root, filepath.Base(archived))
		if err := gcChangeBinding(current, archived, false); err != nil {
			return err
		}
	}
	for _, snap := range snapshots {
		id := snap.Contract.DelegationID
		if snap.MergedVerifiedSHA == nil || id == nil || !settled[*id] {
			continue
		}
		path, e1 := InstancePath(s, string(snap.TargetRef), false)
		cold, e2 := s.Archive(kind, true)
		if err := errors.Join(e1, e2); err != nil {
			return err
		}
		archived := filepath.Join(cold, filepath.Base(path))
		if err := gcChangeBinding(path, archived, true); err != nil {
			return err
		}
	}
	return nil
}

func gcChangeBinding(path, archived string, pin bool) error {
	same, err := ArchivedBinding(path, archived)
	if err != nil || same {
		return err
	}
	if pin {
		err = os.Link(path, archived)
	} else {
		err = os.Remove(archived)
	}
	if err != nil {
		return err
	}
	return atomicio.SyncDirectory(filepath.Dir(archived))
}
