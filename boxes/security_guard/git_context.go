package securityguard

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

const gitBranchOptionDeny = "Git global option is outside the branch policy."

func pathDenial(raw string, paths ProtectedPaths, boundary string, worker, write, patterns, requireContained bool) (string, error) {
	blocked, err := paths.Touches(raw, TouchOptions{IncludeAncestors: write, GitAdmin: worker, Patterns: patterns})
	if err != nil {
		return "", err
	}
	if blocked {
		return "Command touches a protected path.", nil
	}
	if boundary == "" {
		return "", nil
	}
	inside, err := Contained(raw, boundary, false)
	if err != nil || inside {
		return "", err
	}
	if !write && !requireContained {
		if allowed, err := paths.IsReadonlyAllowed(raw); err != nil || allowed {
			return "", err
		}
	}
	return "Command path is outside the locked checkout.", nil
}

func gitCWD(options []string, cwd string, paths ProtectedPaths, boundary string, worker, readonly bool) (string, bool, error) {
	safe := true
	for _, option := range GitOverrides(options) {
		if directory := option.Directory(); directory != nil {
			if *directory == "" {
				continue
			}
			next, err := Absolute(*directory, cwd, paths.Home)
			if err != nil {
				return "", false, err
			}
			reason, err := pathDenial(next, paths, boundary, worker, false, false, false)
			if err != nil {
				return "", false, err
			}
			if reason != "" {
				return "", false, errors.New(reason)
			}
			cwd = next
		} else {
			name, _, _ := strings.Cut(option.Name, "=")
			safe = safe && (name == "--work-tree" || name == "--git-dir")
			if worker && readonly {
				return "", false, errors.New("Git global option is outside the read-only policy.")
			}
			if worker && (strings.HasPrefix(option.Name, "-c") || strings.HasPrefix(option.Name, "--config-env")) {
				return "", false, errors.New(gitBranchOptionDeny)
			}
		}
	}
	return cwd, safe, nil
}

func branchGitCWD(options []string, cwd, boundary string, paths ProtectedPaths) (string, error) {
	for _, option := range GitOverrides(options) {
		value := option.Directory()
		if value == nil {
			return "", errors.New(gitBranchOptionDeny)
		}
		if *value == "" {
			continue
		}
		next, err := Absolute(*value, cwd, paths.Home)
		if err != nil {
			return "", err
		}
		inside, err := Contained(next, boundary, false)
		if err != nil {
			return "", err
		}
		if !inside {
			return "", errors.New("Git working directory is outside the branch checkout.")
		}
		cwd = next
	}
	root := runtimeenv.ResolvePath(boundary)
	for folder := runtimeenv.ResolvePath(cwd); folder != root; folder = filepath.Dir(folder) {
		if _, err := os.Lstat(filepath.Join(folder, ".git")); !Within(folder, root) || err == nil {
			return "", errors.New("Git working directory belongs to another repository.")
		}
	}
	return cwd, nil
}

var headMutatingGitSubcommands = flagSet("switch", "checkout", "symbolic-ref", "update-ref", "reset", "worktree", "branch", "config")

// The two results are independent: HEAD or environment mutation, and opaque shell execution.
func mutatesGitHeadOrEnv(segment ShellCommand, cwd string, paths ProtectedPaths, assignmentExport bool) (bool, bool, error) {
	isGitAssignment := func(word string) bool { return strings.HasPrefix(word, "GIT_") }
	if slices.ContainsFunc(segment.Words[:segment.Assignments], isGitAssignment) ||
		assignmentExport && slices.ContainsFunc(segment.Words[1:], isGitAssignment) {
		return true, false, nil
	}
	words, _ := VisibleExecution(segment)
	if len(words) == 0 {
		return false, false, nil
	}
	program, err := ProgramName(words[0], cwd, paths.Home)
	if err != nil {
		return false, false, err
	}
	switch program {
	case "export", "declare", "typeset", "local", "unset":
		return slices.ContainsFunc(words[1:], func(word string) bool { return strings.Contains(word, "GIT_") }), false, nil
	case ".", "eval", "source":
		return true, true, nil
	case "git":
		sub, _, _ := GitInvocation(words[1:])
		_, changes := headMutatingGitSubcommands[sub]
		return changes || sub == "" || strings.ContainsAny(sub, "$`"), false, nil
	default:
		return false, IsShell(program), nil
	}
}
