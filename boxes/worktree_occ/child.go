package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

// Child opens the managed worktree while the caller holds branch_policy.
func Child(repo string, state *State, target string, initial worktree.BranchContract, coordinator string) (string, string, string, *worktree.BranchInstanceSnapshot, error) {
	current, err := RefOID(repo, target)
	if err != nil {
		return "", "", "", nil, err
	}
	b, err := LoadBranchSnapshot(state, target)
	if err != nil {
		return "", "", "", nil, err
	}
	replaces := ""
	if current == "" && b != nil {
		replaces = b.InstanceID
	}
	path, short, tip, err := prepareCheckout(repo, state, target, initial.BaseRef, current, false, replaces != "")
	if err != nil {
		return "", "", "", nil, err
	}
	if b == nil || replaces != "" {
		next := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_"+UUID4Hex())
		next.Contract = initial
		if coordinator != "" {
			next.Coordinator = coordinator
		}
		if replaces != "" {
			_, err = Git(path, "switch", "--quiet", "-c", short)
		}
		if err == nil {
			err = SaveBranchSnapshot(state, next, SaveSnapshotOptions{Replaces: replaces})
		}
		if err != nil {
			if replaces != "" {
				err = errors.Join(err, rollbackRebuild(repo, state, target, tip, replaces))
			}
			return "", "", "", nil, err
		}
		b = &next
	}
	return path, short, tip, b, nil
}

func PrepareChildWorktree(repo string, state *State, target, base string, delegated bool) (string, string, string, error) {
	current, err := RefOID(repo, target)
	if err != nil {
		return "", "", "", err
	}
	return prepareCheckout(repo, state, target, base, current, delegated, false)
}

func prepareCheckout(repo string, state *State, target, base, current string, delegated, rebuilding bool) (string, string, string, error) {
	if delegated && current != "" {
		return "", "", "", vocab.NewError("delegate", "DELEGATION_EXISTS", target)
	}
	if !delegated && !vocab.IsOrdinaryBranch(target) {
		if _, err := RequireActiveBranch(state, target, nil, nil); err != nil {
			return "", "", "", err
		}
		if current == "" {
			return "", "", "", vocab.NewError("child", "TARGET_BRANCH_MISSING", target)
		}
	}
	child, short := ChildPath(state, target), vocab.ShortBranchName(target)
	trees, err := Worktrees(repo)
	if err != nil {
		return "", "", "", err
	}
	found := false
	for _, tree := range trees {
		if tree.Branch == target {
			if found || tree.Path != child || !isManagedDirectory(child) {
				return "", "", "", vocab.NewError("child", "CHILD_PATH_OCCUPIED", target)
			}
			found = true
		}
	}
	if found {
		if current == "" {
			return "", "", "", vocab.NewError("child", "TARGET_BRANCH_MISSING", target)
		}
		return child, short, current, nil
	}
	if err := ensureChildParent(state, child, target); err != nil {
		return "", "", "", err
	}
	if current == "" && !delegated {
		if err := RequireClear(state, target, "child", nil); err != nil {
			return "", "", "", err
		}
	}
	tip, err := addChild(repo, child, target, base, current, rebuilding)
	return child, short, tip, err
}

func isManagedDirectory(dir string) bool {
	info, err := os.Stat(dir)
	return err == nil && info.IsDir() && runtimeenv.ResolveCanonicalPath(dir) == dir
}

func ensureChildParent(state *State, child, target string) error {
	dirs := []string{state.WorkspaceRoot}
	if !vocab.IsOrdinaryBranch(target) {
		dirs = append(dirs, filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir))
	}
	for _, dir := range append(dirs, filepath.Dir(child)) {
		if _, err := Directory(dir, true); err != nil {
			return err
		}
	}
	if _, err := os.Lstat(child); !os.IsNotExist(err) {
		return vocab.NewError("child", "CHILD_PATH_OCCUPIED", child)
	}
	return nil
}

func addChild(repo, child, target, base, current string, rebuilding bool) (string, error) {
	short := vocab.ShortBranchName(target)
	args := []string{"worktree", "add", "--quiet"}
	switch {
	case current != "":
		args = append(args, "--", child, short)
	case rebuilding:
		args = append(args, "--detach", "--", child, base)
	default:
		args = append(args, "-b", short, "--", child, base)
	}
	if _, err := Git(repo, args...); err != nil {
		return "", err
	}
	if rebuilding {
		return detachedTip(repo, child)
	}
	return RefOID(repo, target)
}

func detachedTip(repo, child string) (string, error) {
	tip, err := Head(child)
	if err != nil {
		_, cleanup := Git(repo, "worktree", "remove", "--", child)
		return "", errors.Join(err, cleanup)
	}
	return tip, nil
}

func rollbackRebuild(repo string, state *State, target, tip, replaces string) error {
	stored, err := LoadBranchSnapshot(state, target)
	if err != nil || stored == nil || stored.InstanceID != replaces {
		return err
	}
	child, err := RegisteredChild(repo, state, target)
	if err != nil {
		return err
	}
	if child != "" {
		return removeChildCheckout(repo, state, target, tip)
	}
	path := ChildPath(state, target)
	trees, err := Worktrees(repo)
	if err != nil {
		return err
	}
	for _, entry := range trees {
		if entry.Path == path && entry.Branch == "" {
			clean, err := Clean(path, tip, false)
			if err != nil {
				return err
			}
			if !clean {
				break
			}
			if _, err := Git(repo, "worktree", "remove", "--", path); err != nil {
				return err
			}
		}
	}
	current, err := RefOID(repo, target)
	if err == nil && current == tip {
		return removeChildCheckout(repo, state, target, tip)
	}
	return err
}

func CleanChildCheckout(repo string, state *State, target, tip string) (string, error) {
	trees, err := Worktrees(repo)
	if err != nil {
		return "", err
	}
	var entries []WorktreeEntry
	for _, tree := range trees {
		if tree.Branch == target {
			entries = append(entries, tree)
		}
	}
	if len(entries) == 0 {
		return "", nil
	}
	expected, entry := ChildPath(state, target), entries[0]
	if len(entries) == 1 && entry.Path == expected && isManagedDirectory(expected) {
		if entry.Locked {
			return "", vocab.NewError("merge", "CHILD_WORKTREE_LOCKED", entry.Path)
		}
		if ok, err := Clean(expected, tip, false); ok || err != nil {
			return expected, err
		}
	}
	return "", vocab.NewError("merge", "DIRTY_CHILD_WORKTREE", entry.Path)
}

func removeChildCheckout(repo string, state *State, target, tip string) error {
	child, err := CleanChildCheckout(repo, state, target, tip)
	if err != nil {
		return err
	}
	if child != "" {
		if _, err := Git(repo, "worktree", "remove", "--", child); err != nil {
			return err
		}
	}
	_, err = Git(repo, "update-ref", "--no-deref", "-d", target, tip)
	return err
}

func DeleteBranchSnapshot(state *State, target string) error {
	path, err := InstancePath(state, target, false)
	if err != nil {
		return err
	}
	if err := os.Remove(path); err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	return atomicio.SyncDirectory(filepath.Dir(path))
}

func CleanupChild(repo string, state *State, target, tip string) error {
	if err := removeChildCheckout(repo, state, target, tip); err != nil {
		return err
	}
	return DeleteBranchSnapshot(state, target)
}
