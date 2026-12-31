// Command bbx-git-hook is installed under Git's pre-commit and commit-msg names.
package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	occ "bbx-go/boxes/worktree_occ"
	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
)

func main() { run(os.Args, os.Stderr, os.Exit) }

func run(args []string, stderr io.Writer, exit func(int)) {
	var err error
	prefix := "BBX_PRECOMMIT_REJECT"
	switch filepath.Base(args[0]) {
	case "pre-commit":
		err = preCommit(hookGit)
	case "commit-msg":
		prefix = "BBX_COMMIT_MSG_REJECT"
		if len(args) != 2 {
			err = errors.New("Expected commit message path")
		} else {
			err = commitMessage(args[1], hookGit)
		}
	default:
		err = errors.New("Expected pre-commit or commit-msg")
	}
	if err != nil {
		fmt.Fprintf(stderr, "%s: %v\n", prefix, err)
		exit(1)
	}
}

func hookGit(input []byte, args ...string) ([]byte, error) {
	env := map[string]string{}
	for _, key := range []string{"GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE"} {
		if value, ok := os.LookupEnv(key); ok {
			env[key] = value
		}
	}
	result, err := occ.RunGit(".", occ.GitOptions{Input: input, Env: env}, args...)
	return result.Stdout, err
}

func scopeFile(path string) (map[string]any, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	value, err := jsonstrict.Decode(data)
	if err != nil {
		return nil, err
	}
	record, _ := value.(map[string]any)
	scope := map[string]any{}
	for _, key := range []string{"allowed", "protected"} {
		items, ok := record[key].([]any)
		if !ok {
			return nil, errors.New("Scope patterns must be a bounded string array")
		}
		patterns := make([]string, len(items))
		for i, v := range items {
			if patterns[i], ok = v.(string); !ok {
				return nil, errors.New("Invalid scope pattern")
			}
		}
		scope[key], err = pathrules.ScopePatterns(patterns)
		if err != nil {
			return nil, err
		}
	}
	return scope, nil
}

func preCommit(git hooks.Git) error {
	root, err := git(nil, "rev-parse", "--show-toplevel")
	if err != nil {
		return err
	}
	scope, err := scopeFile(filepath.Join(strings.TrimSuffix(string(root), "\n"), ".task-tmp", "scope.json"))
	if err != nil {
		return err
	}
	raw, err := git(nil, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z")
	if err != nil {
		return err
	}
	changes, err := hooks.RawChanges(raw)
	if err != nil {
		return err
	}
	if len(changes) == 0 {
		return errors.New("No staged changes")
	}
	return hooks.CheckChanges(changes, scope, git, "")
}

func commitMessage(path string, git hooks.Git) error {
	var identity [3]string
	for i, key := range []string{"bbx.runId", "bbx.sliceId", "bbx.roundId"} {
		value, err := git(nil, "config", "--local", "--get", key)
		if err != nil {
			return err
		}
		identity[i] = strings.TrimRight(string(value), "\n")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	lines, err := hooks.BodyLines(string(data), identity, true, false)
	if err != nil {
		return err
	}
	return os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0600)
}
