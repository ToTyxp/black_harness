package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

// CheckTree checks directory entries as well as leaves. Two spellings of a
// directory must not alias even when their child names differ.
func CheckTree(repo, tip string) error {
	raw, err := Output(repo, "ls-tree", "-r", "-t", "--name-only", "-z", tip)
	if err != nil {
		return err
	}
	seen := map[string]bool{}
	for _, name := range nulPaths(raw) {
		path, err := pathrules.RepoPath(name)
		if err != nil {
			return err
		}
		key := pathrules.Fold(path)
		if seen[key] || pathrules.IsMetadataPath(path) {
			return vocab.NewError("audit", "UNSAFE_TREE", path)
		}
		seen[key] = true
	}
	return nil
}

// TemporaryIndex materializes the seed tree without touching the real index.
func TemporaryIndex(repo, seed, workTree string, use func(env map[string]string) error) (err error) {
	dir, err := os.MkdirTemp("", "bbx-index-")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(dir)) }()
	env := map[string]string{"GIT_INDEX_FILE": filepath.Join(dir, "index")}
	if workTree != "" {
		env["GIT_WORK_TREE"] = workTree
	}
	if _, err := RunGit(repo, GitOptions{Env: env}, "read-tree", seed); err != nil {
		return err
	}
	return use(env)
}
