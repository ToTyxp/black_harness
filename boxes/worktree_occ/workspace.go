package worktree_occ

import (
	"cmp"
	"errors"
	"os"
	"path/filepath"
	"reflect"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func publishOnce(path string, write func(string) error) error {
	dir := filepath.Dir(path)
	pending := filepath.Join(dir, "."+filepath.Base(path)+"-"+UUID4Hex())
	if err := write(pending); err != nil {
		// The rename may have succeeded before directory sync failed.
		// Remove only the private name allocated above and retain the original error.
		return errors.Join(err, discardPublication(pending))
	}
	linkErr := os.Link(pending, path)
	return cmp.Or(discardPublication(pending), linkErr)
}

func discardPublication(pending string) error {
	err := os.Remove(pending)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return errors.Join(err, atomicio.SyncDirectory(filepath.Dir(pending)))
}

func publishWorkspaceID(state *State, key string) error {
	file := filepath.Join(state.Root, vocab.WorkspaceIDFile)
	err := publishOnce(file, func(p string) error { return atomicio.WriteBytesAtomic(p, []byte(key), 0600) })
	if errors.Is(err, os.ErrExist) {
		got, err := WorkspaceID(state.Common)
		if err == nil && got != key {
			return vocab.NewError("state", "WORKSPACE_ROOT_CONFLICT", file)
		}
		return err
	}
	return err
}

func bindWorkspace(state *State, key, path string, expected map[string]any) error {
	err := publishOnce(path, func(p string) error { return WriteJSON(p, expected) })
	if errors.Is(err, os.ErrExist) {
		_, _, _, err = CheckWorkspaceBinding(state, key)
	}
	return err
}

func EnsureWorkspaceIdentity(repo string, state *State) error {
	key, published, err := readWorkspaceID(state.Common)
	if err != nil {
		return err
	}
	root := workspaceRoot(repo, key)
	if state.WorkspaceRoot != root {
		state.WorkspaceRoot = root
	}
	if _, err := Directory(root, true); err != nil {
		return err
	}
	path, record, expected, err := CheckWorkspaceBinding(state, key)
	if err != nil {
		return err
	}
	if !published {
		if err := publishWorkspaceID(state, key); err != nil {
			return err
		}
	}
	if record == nil {
		return bindWorkspace(state, key, path, expected)
	}
	if reflect.DeepEqual(record, expected) {
		return nil
	}
	if err := repairWorktrees(repo, state); err != nil {
		return err
	}
	if err := relocateRuns(state, record["common_git"].(string)); err != nil {
		return err
	}
	return WriteJSON(path, expected)
}
