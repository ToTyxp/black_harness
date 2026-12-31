package atomicio

import (
	"errors"
	"fmt"
	"os"
	"syscall"
)

const lockFlags = os.O_RDWR | syscall.O_NOFOLLOW | syscall.O_NONBLOCK

// LockPathError distinguishes a non-regular or replaced lock from an I/O failure.
type LockPathError struct{ Path, Reason string }

func (e *LockPathError) Error() string { return fmt.Sprintf("%s: %s", e.Reason, e.Path) }

func lockRegular(file *os.File, blocking bool) error {
	opened, err := file.Stat()
	if err != nil {
		return err
	}
	if !opened.Mode().IsRegular() {
		return &LockPathError{file.Name(), "Expected a regular lock file"}
	}
	mode := syscall.LOCK_EX
	if !blocking {
		mode |= syscall.LOCK_NB
	}
	if err := syscall.Flock(int(file.Fd()), mode); err != nil {
		return err
	}
	current, err := os.Lstat(file.Name())
	if err != nil {
		return err
	}
	if !os.SameFile(opened, current) {
		return &LockPathError{file.Name(), "Lock file replaced"}
	}
	return nil
}

// FileLock creates the dedicated sidecar when needed. Close the returned
// descriptor to release the lock, leaving the sidecar in place.
func FileLock(path string, blocking bool) (*os.File, error) {
	f, err := os.OpenFile(path, lockFlags|os.O_CREATE, privateMode)
	if err != nil {
		return nil, err
	}
	if err = lockRegular(f, blocking); err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

// TryLockExisting returns "missing" or "busy" without a handle. On "acquired"
// the caller must close the returned descriptor. It never creates anything.
func TryLockExisting(path string) (*os.File, string, error) {
	f, err := os.OpenFile(path, lockFlags, 0)
	if errors.Is(err, os.ErrNotExist) {
		return nil, "missing", nil
	}
	if err != nil {
		return nil, "", err
	}
	if err = lockRegular(f, false); err != nil {
		f.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, "busy", nil
		}
		return nil, "", err
	}
	return f, "acquired", nil
}
