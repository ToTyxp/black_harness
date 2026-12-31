package atomicio

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
)

// RemoveTreeOwned operates below a trusted parent. Root handles keep recursion
// anchored to open directories, including when a name is concurrently moved.
func RemoveTreeOwned(path string) error {
	name := filepath.Base(path)
	if name == "." || name == ".." || name == "/" {
		return errors.New("Expected a named directory")
	}
	dir := parentDir(path)
	parent, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer parent.Close()
	if _, err := sameDirectory(parent, os.Lstat, dir); err != nil {
		return err
	}
	return removeDirectory(parent, name, uint32(os.Getuid()))
}

// OpenRoot can follow a final symlink. Compare the actual directory with the
// non-following stat before touching its contents and before removing it.
func sameDirectory(dir *os.Root, lstat func(string) (fs.FileInfo, error), name string) (fs.FileInfo, error) {
	opened, err := dir.Stat(".")
	if err != nil {
		return nil, err
	}
	named, err := lstat(name)
	if err != nil {
		return nil, err
	}
	if !os.SameFile(opened, named) {
		return nil, fmt.Errorf("Directory replaced during cleanup: %s", name)
	}
	return opened, nil
}

func removeDirectory(parent *os.Root, name string, uid uint32) error {
	dir, err := parent.OpenRoot(name)
	if err != nil {
		return err
	}
	defer dir.Close()
	opened, err := sameDirectory(dir, parent.Lstat, name)
	if err != nil {
		return err
	}
	if err := clearDirectory(dir, opened, uid); err != nil {
		return err
	}
	return unlinkDirectory(parent, name, dir)
}

func unlinkDirectory(parent *os.Root, name string, dir *os.Root) error {
	if _, err := sameDirectory(dir, parent.Lstat, name); err != nil {
		return err
	}
	return parent.Remove(name)
}

func clearDirectory(dir *os.Root, info fs.FileInfo, uid uint32) error {
	if info.Sys().(*syscall.Stat_t).Uid != uid {
		return fmt.Errorf("%w: Directory belongs to another user: %s", fs.ErrPermission, filepath.Base(dir.Name()))
	}
	if mode := info.Mode().Perm(); mode&0700 != 0700 {
		if err := dir.Chmod(".", mode|0700); err != nil {
			return err
		}
	}
	entries, err := fs.ReadDir(dir.FS(), ".")
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if entry.IsDir() {
			err = removeDirectory(dir, entry.Name(), uid)
		} else {
			err = dir.Remove(entry.Name())
		}
		if err != nil {
			return err
		}
	}
	return nil
}
