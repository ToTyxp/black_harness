// Package apphold protects the app-server process group while the pool is owned.
package apphold

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/stops"
)

const (
	lockName   = "app-hold.lock"
	recordName = "app-server.json"
)

func validLock(file *os.File) bool {
	info, err := file.Stat()
	return err == nil && info.Mode() == 0600 && info.Sys().(*syscall.Stat_t).Uid == uint32(os.Getuid())
}

func acquire(file *os.File) error {
	return syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
}

func Released(config string) (bool, error) {
	f, err := os.OpenFile(filepath.Join(config, lockName), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return false, err
	}
	defer f.Close()
	return validLock(f) && acquire(f) == nil, nil
}

func Publish(config, instance string, pid int) error {
	data, err := protocol.Encode(protocol.Message{"pool_instance_id": instance, "pool_pid": os.Getpid(), "app_pid": pid, "app_pgid": pid})
	if err != nil {
		return err
	}
	return home.WritePrivate(filepath.Join(config, recordName), data)
}

func owner(config, instance string) (int, error) {
	data, err := stops.ReadPrivate(filepath.Join(config, recordName))
	if err != nil {
		return 0, err
	}
	if len(data) != 4 {
		return 0, errors.New("Invalid app-server record")
	}
	pool, _ := data["pool_instance_id"].(string)
	parent, _ := data["pool_pid"].(int)
	pid, _ := data["app_pid"].(int)
	group, _ := data["app_pgid"].(int)
	if pid <= 1 || pid > 1<<31-1 || group != pid || pid == syscall.Getpgrp() || parent <= 0 || pool == "" || instance != "" && instance != pool {
		return 0, errors.New("Invalid app-server ownership")
	}
	return pid, nil
}

// An inherited lock may outlive the group leader. Recheck the lock after
// resolving the group and never signal a stale record after its release.
func signalOwner(config, instance string, file *os.File, sig syscall.Signal) error {
	pid, err := owner(config, instance)
	if err != nil {
		return err
	}
	group, err := syscall.Getpgid(pid)
	if err == syscall.ESRCH {
		group = pid
	}
	if group != pid {
		return err
	}
	if err = acquire(file); err != syscall.EWOULDBLOCK {
		return err
	}
	err = syscall.Kill(-pid, sig)
	if err == syscall.ESRCH {
		return nil
	}
	return err
}

func claim(config, instance string, file *os.File, deadline time.Time) error {
	if !validLock(file) {
		return errors.New("Invalid app-server lock")
	}
	for _, sig := range []syscall.Signal{syscall.SIGTERM, syscall.SIGKILL} {
		if err := acquire(file); err != syscall.EWOULDBLOCK {
			return err
		}
		if err := signalOwner(config, instance, file, sig); err != nil {
			return err
		}
		until := time.Now().Add(min(time.Until(deadline), defaults.ProcessShutdownTimeout))
		for time.Now().Before(until) {
			if err := acquire(file); err != syscall.EWOULDBLOCK {
				return err
			}
			time.Sleep(min(defaults.PoolLockPoll, time.Until(until)))
		}
	}
	return finalClaim(file)
}

func finalClaim(file *os.File) error {
	if err := acquire(file); err == syscall.EWOULDBLOCK {
		return errors.New("App-server still holds its lock")
	} else {
		return err
	}
}

func hold(config, instance string, deadline time.Time) (*os.File, error) {
	file, err := os.OpenFile(filepath.Join(config, lockName), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	if err = claim(config, instance, file, deadline); err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
}

// Hold transfers ownership of the descriptor to the caller. Pass it to the
// child via ExtraFiles before closing the parent's copy.
func Hold(config string, deadline time.Time) (*os.File, error) {
	return hold(config, "", deadline)
}

func Reap(config string, deadline time.Time, instance string) bool {
	file, err := hold(config, instance, deadline)
	if err != nil {
		return false
	}
	return file.Close() == nil
}
