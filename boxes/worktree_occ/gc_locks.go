package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

type gcLock struct {
	path   string
	owners []string
}

// probeGCLock holds exactly one existing descriptor, including during a
// possible removal. A dry run never creates a lock or its parent directory.
func probeGCLock(path string, visit func() error) (string, error) {
	f, status, err := atomicio.TryLockExisting(path)
	if err != nil || status != "acquired" {
		return status, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.Size() != 0 {
		return status, err
	}
	return status, visit()
}

func gcLockBindings(state *State, runs []map[string]any) (map[string][]string, error) {
	bindings := map[string][]string{}
	for _, run := range runs {
		rid := run["run_id"].(string)
		items := run["slices"].(map[string]any)
		for sid := range items {
			path, err := state.LockPath(rid, &sid, false)
			if err != nil {
				return nil, err
			}
			bindings[path] = []string{rid}
			stem := rid + "__" + sid
			bindings[stem] = append(bindings[stem], rid)
		}
	}
	return bindings, nil
}

func gcLockOwners(path string, slice bool, bindings map[string][]string) []string {
	stem := strings.TrimSuffix(filepath.Base(path), ".lock")
	if !slice {
		return []string{stem}
	}
	if ids := bindings[path]; len(ids) > 0 {
		return ids
	}
	if ids := bindings[stem]; len(ids) > 0 {
		return ids
	}
	id, _, _ := strings.Cut(stem, "__")
	return []string{id}
}

func scanGCLocks(state *State, runs []map[string]any) (map[string]bool, []gcLock, error) {
	bindings, err := gcLockBindings(state, runs)
	if err != nil {
		return nil, nil, err
	}
	busy := map[string]bool{}
	var files []gcLock
	for _, parent := range []string{state.Root, filepath.Join(state.Root, vocab.LocksSubdir)} {
		for _, kind := range []string{vocab.RunLocksSubdir, vocab.SliceLocksSubdir} {
			dir, err := Directory(filepath.Join(parent, kind), false)
			if err != nil {
				return nil, nil, err
			}
			paths, err := Scan(dir, "*.lock", parent != state.Root)
			if err != nil {
				return nil, nil, err
			}
			for _, path := range paths {
				ids := gcLockOwners(path, kind == vocab.SliceLocksSubdir, bindings)
				status, err := probeGCLock(path, func() error {
					files = append(files, gcLock{path, ids})
					return nil
				})
				if err != nil {
					return nil, nil, err
				}
				if status == "busy" {
					for _, id := range ids {
						busy[id] = true
					}
				}
			}
		}
	}
	files = slices.DeleteFunc(files, func(f gcLock) bool {
		return slices.ContainsFunc(f.owners, func(id string) bool { return busy[id] })
	})
	return busy, files, nil
}

func (f gcLock) reclaimable(known, settled map[string]bool, targeted bool) bool {
	allSettled, orphan := true, true
	for _, id := range f.owners {
		allSettled = allSettled && settled[id]
		orphan = orphan && !known[id]
	}
	return allSettled || !targeted && orphan
}

func (out gcReport) collectLocks(files []gcLock, known, settled map[string]bool, targeted, apply bool) error {
	for _, f := range files {
		if !f.reclaimable(known, settled, targeted) {
			continue
		}
		_, err := probeGCLock(f.path, func() error { return out.path("locks", f.path, true, apply, os.Remove) })
		if err != nil {
			return err
		}
	}
	return nil
}
