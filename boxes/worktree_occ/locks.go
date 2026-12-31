package worktree_occ

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type lockRank int

const (
	policyRank lockRank = iota
	runRank
	sliceRank
	graphRank
)

// Locks belongs to a single operation chain. Pass the same scope to nested
// calls; concurrent operations must start separate scopes via State.Locks.
type Locks struct {
	state *State
	held  map[string]lockRank
}

func (s *State) Locks() *Locks {
	return &Locks{state: s, held: make(map[string]lockRank)}
}

func acquireStateLock(path string, blocking bool) (*os.File, error) {
	f, err := atomicio.FileLock(path, blocking)
	var bad *atomicio.LockPathError
	switch {
	case errors.Is(err, syscall.EWOULDBLOCK):
		return nil, vocab.NewError("lock", "SLICE_LOCK_BUSY", path)
	case errors.As(err, &bad):
		return nil, vocab.NewError("lock", "BAD_LOCK_PATH", path)
	}
	return f, err
}

func (l *Locks) ordered(path string, rank lockRank, blocking bool) (func(), error) {
	key := filepath.Join(runtimeenv.ResolveCanonicalPath(filepath.Dir(path)), filepath.Base(path))
	for _, level := range l.held {
		if level > rank {
			return nil, vocab.NewError("lock", "LOCK_ORDER_VIOLATION", path)
		}
	}
	if _, exists := l.held[key]; exists {
		if rank == sliceRank {
			return nil, vocab.NewError("lock", "SLICE_LOCK_BUSY", path)
		}
		return func() {}, nil
	}
	f, err := acquireStateLock(path, blocking)
	if err != nil {
		return nil, err
	}
	l.held[key] = rank
	return func() {
		delete(l.held, key)
		f.Close()
	}, nil
}

func (l *Locks) PolicyLock() (func(), error) {
	root, err := Directory(l.state.Root, true)
	if err != nil {
		return nil, err
	}
	release, err := l.ordered(filepath.Join(root, vocab.PolicyLockFile), policyRank, true)
	if err != nil || l.state.Primary == "" {
		return release, err
	}
	if err := EnsureWorkspaceIdentity(l.state.Primary, l.state); err != nil {
		release()
		return nil, err
	}
	return release, nil
}

// LockPath uses a NUL-delimited identity so pairs with equal stems still
// map to independent lock shards. A nil sliceID selects the run lock.
func (s *State) LockPath(runID string, sliceID *string, create bool) (string, error) {
	kind, key, width, stem := vocab.RunLocksSubdir, runID, 2, runID
	if sliceID != nil {
		kind, key, width, stem = vocab.SliceLocksSubdir, runID+"\x00"+*sliceID, 16, runID+"__"+*sliceID
	}
	root, err := s.Subdir(vocab.LocksSubdir, create)
	if err != nil {
		return "", err
	}
	shard := fmt.Sprintf("%x", sha256.Sum256([]byte(key)))[:width]
	for _, name := range []string{kind, shard} {
		root, err = Directory(filepath.Join(root, name), create)
		if err != nil {
			return "", err
		}
	}
	return filepath.Join(root, stem+".lock"), nil
}

func (l *Locks) RunLock(runID string) (func(), error) {
	path, err := l.state.LockPath(runID, nil, true)
	if err != nil {
		return nil, err
	}
	return l.ordered(path, runRank, true)
}

func (l *Locks) SliceLock(runID, sliceID string, blocking bool) (func(), error) {
	path, err := l.state.LockPath(runID, &sliceID, true)
	if err != nil {
		return nil, err
	}
	return l.ordered(path, sliceRank, blocking)
}

func validInstanceName(id string) bool {
	return id != "" && id != "." && id != ".." && !strings.ContainsAny(id, "/\x00")
}

func (l *Locks) InstanceJJLock(instanceID string) (func(), error) {
	if !validInstanceName(instanceID) {
		return nil, vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", instanceID)
	}
	dir, err := l.state.Subdir(vocab.JJLocksSubdir, true)
	if err != nil {
		return nil, err
	}
	return l.ordered(filepath.Join(dir, instanceID+".lock"), graphRank, true)
}

func (l *Locks) SliceTransaction(runID, sliceID string, blocking bool) (func(), error) {
	policy, err := l.PolicyLock()
	if err != nil {
		return nil, err
	}
	run, err := l.RunLock(runID)
	if err != nil {
		policy()
		return nil, err
	}
	slice, err := l.SliceLock(runID, sliceID, blocking)
	if err != nil {
		run()
		policy()
		return nil, err
	}
	return func() { slice(); run(); policy() }, nil
}
