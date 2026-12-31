// Package worktree_occ owns linked-worktree state, submissions, and verification.
package worktree_occ

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type State struct {
	Common        string
	Root          string
	WorkspaceRoot string
	Primary       string
	ConfigDir     string
}

func NewState(common, workspaceRoot string) *State {
	return &State{Common: common, Root: filepath.Join(common, "bbx"), WorkspaceRoot: workspaceRoot}
}

// Directory checks even existing paths before allowing access to a state subtree.
func Directory(path string, create bool) (string, error) {
	if create {
		if err := os.Mkdir(path, 0700); err != nil && !errors.Is(err, fs.ErrExist) {
			return "", err
		}
	}
	info, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) || err == nil && info.IsDir() {
		return path, nil
	}
	return "", vocab.NewError("state", "BAD_STATE_PATH", path)
}

func (s *State) Subdir(name string, create bool) (string, error) {
	root, err := Directory(s.Root, create)
	if err != nil {
		return "", err
	}
	return Directory(filepath.Join(root, name), create)
}

func (s *State) Archive(name string, create bool) (string, error) {
	root, err := s.Subdir(vocab.ArchiveSubdir, create)
	if err != nil {
		return "", err
	}
	return Directory(filepath.Join(root, name), create)
}

func WriteJSON(path string, data any) error {
	return atomicio.WriteJSONAtomic(path, data, nil)
}

type TimedRecord struct {
	MtimeNS int64
	Data    map[string]any
}

func badRecord(path string, err error) error {
	return vocab.NewError("state", "BAD_STATE_RECORD", fmt.Sprintf("%s: %v", path, err))
}

func readOpenedRecord(f *os.File) (*TimedRecord, error) {
	info, err := f.Stat()
	if err != nil {
		return nil, badRecord(f.Name(), err)
	}
	if !info.Mode().IsRegular() {
		return nil, badRecord(f.Name(), errors.New("Expected a regular file"))
	}
	raw, err := jsonstrict.Read(f)
	if err != nil {
		return nil, badRecord(f.Name(), err)
	}
	row, ok := raw.(map[string]any)
	if !ok {
		return nil, badRecord(f.Name(), errors.New("Expected a JSON object"))
	}
	return &TimedRecord{MtimeNS: info.ModTime().UnixNano(), Data: row}, nil
}

// ReadJSONWithMtime reads contents and the timestamp through a single descriptor.
// Missing records return (nil,nil). Other failures are never treated as absence.
func ReadJSONWithMtime(path string) (*TimedRecord, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, badRecord(path, err)
	}
	defer f.Close()
	return readOpenedRecord(f)
}

func ReadJSON(path string) (map[string]any, error) {
	record, err := ReadJSONWithMtime(path)
	if record == nil {
		return nil, err
	}
	return record.Data, nil
}

func Scan(root, pattern string, recursive bool) ([]string, error) {
	entries, err := os.ReadDir(root)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, badRecord(root, err)
	}
	var paths, children []string
	for _, entry := range entries {
		path := filepath.Join(root, entry.Name())
		if recursive && entry.IsDir() {
			children = append(children, path)
		}
		match, err := filepath.Match(pattern, entry.Name())
		if err != nil {
			return nil, err
		}
		if match {
			paths = append(paths, path)
		}
	}
	for _, child := range children {
		nested, err := Scan(child, pattern, true)
		if err != nil {
			return nil, err
		}
		paths = append(paths, nested...)
	}
	return paths, nil
}

func (s *State) RequestPath(requestID string, create bool) (string, error) {
	dir, err := s.Subdir(vocab.RequestsSubdir, create)
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, fmt.Sprintf("%x.json", sha256.Sum256([]byte(requestID)))), nil
}

// IndexRequest is called while holding the policy lock.
func (s *State) IndexRequest(request map[string]any) error {
	id, ok := request["request_id"].(string)
	if !ok {
		return vocab.NewError("state", "BAD_STATE_RECORD", "request_id")
	}
	path, err := s.RequestPath(id, true)
	if err != nil {
		return err
	}
	existing, err := ReadJSON(path)
	if err != nil {
		return err
	}
	if existing == nil {
		return WriteJSON(path, request)
	}
	// Decoded arrays have type []any even when the caller supplied []string.
	// Compare the wire objects with deterministic key order.
	options := jsonstrict.Options{SortKeys: true}
	stored, storedErr := jsonstrict.MarshalWith(existing, options)
	proposed, proposedErr := jsonstrict.MarshalWith(request, options)
	if storedErr != nil || proposedErr != nil || !bytes.Equal(stored, proposed) {
		return vocab.NewError("lease", "REQUEST_CONFLICT", id)
	}
	return nil
}
