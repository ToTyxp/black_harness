package container

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/primitives/runtimeenv"
)

// OpenOCCWriter pins an installed runtime until the caller closes the returned
// descriptor. A source checkout needs no release lock and returns nil, nil.
// An inherited descriptor must continue to hold the lock after the parent exits.
func OpenOCCWriter(configDir, runtimeRoot string) (*os.File, error) {
	if filepath.Base(runtimeRoot) != "bbx-runtime" {
		return nil, nil
	}
	if err := os.MkdirAll(configDir, 0700); err != nil {
		return nil, err
	}
	file, err := os.OpenFile(filepath.Join(configDir, defaults.OCCWritersLock), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err := lockCurrent(file, runtimeRoot); err != nil {
		return nil, errors.Join(err, file.Close())
	}
	return file, nil
}

// Check after acquiring the lock: a release may have switched while we waited.
func lockCurrent(file *os.File, root string) error {
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_SH); err != nil {
		return err
	}
	return runtimeenv.VerifyCurrentSnapshot(root)
}
