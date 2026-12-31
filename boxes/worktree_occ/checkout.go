package worktree_occ

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const maxChildStem = 48

func pathWorkspaceID(path string) string {
	digest := sha256.Sum256([]byte(path))
	return fmt.Sprintf("%x", digest[:8])
}

func ChildPath(state *State, target string) string {
	root := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir)
	if !vocab.IsOrdinaryBranch(target) {
		root = filepath.Join(root, vocab.DelegationWorktreesDir)
	}
	stem := []rune(filepath.Base(target))
	return filepath.Join(root, string(stem[:min(maxChildStem, len(stem))])+"-"+pathWorkspaceID(target))
}

func WorkerPath(state *State, runID, sliceID string) string {
	return filepath.Join(state.WorkspaceRoot, runID, "wt-"+sliceID)
}

// RegisteredChild requires a unique reciprocal registration and the canonical
// managed path. A duplicate checkout or a symlink never establishes ownership.
func RegisteredChild(repo string, state *State, target string) (string, error) {
	child := ChildPath(state, target)
	st, err := os.Stat(child)
	if err != nil || !st.IsDir() || runtimeenv.ResolveCanonicalPath(child) != child {
		return "", nil
	}
	trees, err := Worktrees(repo)
	count := 0
	for _, entry := range trees {
		if entry.Branch == target {
			if entry.Path != child {
				return "", nil
			}
			count++
		}
	}
	if count == 1 {
		return child, nil
	}
	return "", err
}

func CheckoutForUpdate(repo, ref string, required bool) (string, error) {
	list, err := Worktrees(repo)
	if err != nil {
		return "", err
	}
	var matches []string
	for _, entry := range list {
		if entry.Branch == ref {
			matches = append(matches, entry.Path)
		}
	}
	if len(matches) > 1 || required && len(matches) == 0 {
		return "", vocab.NewError("land", "WORKTREE_MISMATCH", ref)
	}
	if len(matches) == 0 {
		return "", nil
	}
	return matches[0], nil
}

func NeedsCheckoutUpdate(checkout, ref, old, new string, recovering bool) (bool, error) {
	current, err := Line(checkout, "symbolic-ref", "--no-recurse", "HEAD")
	if err != nil {
		return false, err
	}
	if current != ref {
		return false, vocab.NewError("land", "WORKTREE_MISMATCH", checkout)
	}
	if clean, err := Clean(checkout, old, false); err != nil || clean {
		return err == nil && new != old, err
	}
	if recovering && new != old {
		if clean, err := Clean(checkout, new, false); err != nil || clean {
			return false, err
		}
	}
	return false, vocab.NewError("land", "DIRTY_WORKTREE", checkout)
}
