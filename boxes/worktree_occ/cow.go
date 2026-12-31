package worktree_occ

import (
	"errors"
	"path/filepath"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func deliveryCheckout(repo string, s *State) bool {
	children := filepath.Join(s.WorkspaceRoot, vocab.ChildWorktreesDir)
	parent := filepath.Dir(repo)
	return parent == children || parent == filepath.Join(children, vocab.DelegationWorktreesDir)
}

func freezeCheckout(repo string, s *State) (string, string, error) {
	delivery := deliveryCheckout(repo, s)
	if delivery {
		unlock, err := s.Locks().PolicyLock()
		if err != nil {
			return "", "", err
		}
		defer unlock()
	}
	head, e1 := Head(repo)
	base, e2 := RefOID(repo, vocab.MainRef)
	if err := errors.Join(e1, e2); err != nil {
		return "", "", err
	}
	if delivery {
		clean, e1 := Clean(repo, head, false)
		current, e2 := Head(repo)
		if err := errors.Join(e1, e2); err != nil {
			return "", "", err
		}
		if !clean || current != head {
			return "", "", vocab.NewError("exec", "DIRTY_CHILD_WORKTREE", "Commit or clear pending changes before CoW: "+repo)
		}
	}
	return head, base, nil
}

// CreateCowSandbox freezes the source refs under the delivery policy lock.
// The potentially slow object transfer always runs after releasing that lock.
func CreateCowSandbox(repo, configDir string) (worktree.CowHandle, func() error, error) {
	repo = runtimeenv.ResolvePath(repo)
	_, state, err := Repository(repo, configDir)
	if err != nil {
		return worktree.CowHandle{}, nil, err
	}
	head, base, err := freezeCheckout(repo, state)
	if err != nil {
		return worktree.CowHandle{}, nil, err
	}
	s, err := CowSandboxAt(repo, head, base, vocab.MainRef, configDir)
	if err != nil {
		return worktree.CowHandle{}, nil, err
	}
	return worktree.CowHandle{Checkout: s.Checkout, MarkStopped: s.MarkStopped}, s.Close, nil
}
