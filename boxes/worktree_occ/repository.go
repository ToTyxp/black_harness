package worktree_occ

import (
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	workspaceKeyPattern = "^[a-zA-Z0-9_-]{16,64}$"
	workspaceReadLimit  = 66
)

// WorkspaceID is a persistent identity once published. Before first use the
// common Git directory determines it without writing any workspace state.
func WorkspaceID(common string) (string, error) {
	key, _, err := readWorkspaceID(common)
	return key, err
}

func readWorkspaceID(common string) (string, bool, error) {
	dir, err := Directory(filepath.Join(common, "bbx"), false)
	if err != nil {
		return "", false, err
	}
	path := filepath.Join(dir, vocab.WorkspaceIDFile)
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if errors.Is(err, os.ErrNotExist) {
		return pathWorkspaceID(common), false, nil
	}
	bad := vocab.NewError("state", "BAD_STATE_RECORD", path)
	if err != nil {
		return "", false, bad
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return "", false, bad
	}
	data, err := io.ReadAll(io.LimitReader(file, workspaceReadLimit))
	key := strings.TrimSuffix(string(data), "\n")
	if err != nil || !regexp.MustCompile(workspaceKeyPattern).MatchString(key) {
		return "", false, bad
	}
	return key, true, nil
}

func workspaceRoot(primary, key string) string {
	return filepath.Join(filepath.Dir(primary), vocab.WorktreeRootPrefix+key)
}

func matchesWorkspaceOwner(record, expected map[string]any, owner os.FileInfo) bool {
	previous, ok := record["common_git"].(string)
	if !ok || !filepath.IsAbs(previous) {
		return false
	}
	ownerRecord := maps.Clone(expected)
	ownerRecord["common_git"] = previous
	if !reflect.DeepEqual(record, ownerRecord) {
		return false
	}
	old, err := os.Stat(previous)
	return errors.Is(err, os.ErrNotExist) || err == nil && os.SameFile(old, owner)
}

// CheckWorkspaceBinding refuses a copied identity claiming another repository's
// root. A genuine rename retains both the device and the inode.
func CheckWorkspaceBinding(state *State, key string) (string, map[string]any, map[string]any, error) {
	root, err := Directory(state.WorkspaceRoot, false)
	if err != nil {
		return "", nil, nil, err
	}
	path := filepath.Join(root, vocab.WorkspaceBindingFile)
	info, err := os.Stat(state.Common)
	if err != nil {
		return "", nil, nil, err
	}
	stat := info.Sys().(*syscall.Stat_t)
	expected := map[string]any{"version": 1, "workspace_id": key, "common_git": state.Common, "common_dev": int(stat.Dev), "common_ino": int(stat.Ino)}
	record, err := ReadJSON(path)
	if err != nil {
		return "", nil, nil, err
	}
	conflict := vocab.NewError("state", "WORKSPACE_ROOT_CONFLICT", path)
	if record != nil {
		if !matchesWorkspaceOwner(record, expected, info) {
			return "", nil, nil, conflict
		}
	} else if key != pathWorkspaceID(state.Common) {
		files, err := Scan(root, "*", false)
		if err != nil {
			return "", nil, nil, err
		}
		if len(files) > 0 {
			return "", nil, nil, conflict
		}
	}
	return path, record, expected, nil
}

func Repository(repo, configDir string) (string, *State, error) {
	repo = runtimeenv.ResolveCanonicalPath(repo)
	path, err := Line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
	if err != nil {
		return "", nil, err
	}
	return resolveRepository(repo, runtimeenv.ResolveCanonicalPath(path), configDir)
}

func resolveRepository(repo, common, configDir string) (string, *State, error) {
	trees, err := Worktrees(repo)
	if err != nil {
		return "", nil, err
	}
	return bindRepository(trees, common, configDir)
}

func bindRepository(trees []WorktreeEntry, common, configDir string) (string, *State, error) {
	if len(trees) == 0 {
		return "", nil, vocab.NewError("git", "GIT_FAILED", "Missing primary worktree")
	}
	primary := trees[0].Path
	key, err := WorkspaceID(common)
	if err != nil {
		return "", nil, err
	}
	state := NewState(common, workspaceRoot(primary, key))
	if _, _, _, err := CheckWorkspaceBinding(state, key); err != nil {
		return "", nil, err
	}
	if configDir == "" {
		configDir = runtimeenv.ResolveConfigDir(nil)
	}
	state.Primary, state.ConfigDir = primary, configDir
	return primary, state, nil
}
