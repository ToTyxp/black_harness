package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func reclaimableChild(repo, path string) (bool, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return true, nil
	}
	if err != nil || !info.IsDir() || runtimeenv.ResolvePath(path) != path {
		return false, err
	}
	head, err := Head(path)
	if err != nil {
		return false, err
	}
	anchor, err := Line(repo, "for-each-ref", "--count=1", "--contains", head, "refs/heads/", "refs/tags/")
	if err != nil || anchor == "" {
		return false, err
	}
	clean, err := Clean(path, head, false)
	if err != nil || !clean {
		return false, err
	}
	other, err := Output(path, "ls-files", "--others", "-z")
	return len(other) == 0, err
}

func (out gcReport) collectChildren(repo string, state *State, v gcOwnership, deputies map[string]bool, trees []WorktreeEntry, apply bool) error {
	root := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir)
	delegated := filepath.Join(root, vocab.DelegationWorktreesDir)
	reserved := map[string]bool{}
	for _, snapshot := range v.snapshots {
		reserved[ChildPath(state, string(snapshot.TargetRef))] = true
	}
	for _, entry := range trees {
		path := entry.Path
		parent := filepath.Dir(path)
		if deputies[entry.Branch] || parent != root && parent != delegated || reserved[path] || path == repo || entry.Locked {
			continue
		}
		safe, err := reclaimableChild(repo, path)
		if err != nil {
			return err
		}
		if err = out.path("children", path, safe, apply, func(target string) error {
			_, err := Git(repo, "worktree", "remove", "--", target)
			return err
		}); err != nil {
			return err
		}
	}
	return nil
}
