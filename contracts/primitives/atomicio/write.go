// Package atomicio provides durable same-directory replacement, sidecar
// locks and owned-tree cleanup. The caller owns the parent directory.
package atomicio

import (
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/jsonstrict"
)

const privateMode fs.FileMode = 0600

// Split without collapsing ".." across a symlink. Staging and cleanup
// must target the same physical parent as the caller's path.
func parentDir(path string) string {
	dir, _ := filepath.Split(strings.TrimRight(path, "/"))
	if dir == "" {
		return "."
	}
	if dir = strings.TrimRight(dir, "/"); dir == "" {
		return "/"
	}
	return dir
}

func SyncDirectory(path string) error {
	dir, err := os.OpenFile(path, os.O_RDONLY|syscall.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	return errors.Join(dir.Sync(), dir.Close())
}

type stagedFile interface {
	io.Writer
	Chmod(fs.FileMode) error
	Sync() error
}

func stage(file stagedFile, data []byte, mode fs.FileMode) error {
	if _, err := file.Write(data); err != nil {
		return err
	}
	if err := file.Chmod(mode); err != nil {
		return err
	}
	return file.Sync()
}

// WriteBytesAtomic publishes only after the new inode is synced and closed.
// A directory-sync error is reported after the replacement has occurred.
func WriteBytesAtomic(path string, data []byte, mode fs.FileMode) error {
	parent := parentDir(path)
	f, err := os.CreateTemp(parent, "."+filepath.Base(path)+".")
	if err != nil {
		return err
	}
	name := f.Name()
	err = errors.Join(stage(f, data, mode), f.Close())
	if err == nil {
		err = os.Rename(name, path)
	}
	if err != nil {
		return errors.Join(err, os.Remove(name))
	}
	return SyncDirectory(parent)
}

type JSONOptions struct {
	Mode                  fs.FileMode
	SortKeys, EnsureASCII bool
	Indent                *string
}

// WriteJSONAtomic appends exactly one newline. Nil selects private permissions,
// sorted keys and ASCII escapes. A non-nil options value specifies every field.
func WriteJSONAtomic(path string, value any, options *JSONOptions) error {
	if options == nil {
		options = &JSONOptions{Mode: privateMode, SortKeys: true, EnsureASCII: true}
	}
	data, err := jsonstrict.MarshalWith(value, jsonstrict.Options{SortKeys: options.SortKeys, EnsureASCII: options.EnsureASCII, Indent: options.Indent})
	if err != nil {
		return err
	}
	return WriteBytesAtomic(path, append(data, '\n'), options.Mode)
}
