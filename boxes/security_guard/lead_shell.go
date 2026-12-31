package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/vocab"
)

type leadShellScope struct {
	Commands      []ShellCommand
	CWD, Boundary string
	Mode          BranchLeadMode
	Frozen        bool
}

func sourceGate(binding guard.BranchBindingLookup, lock guard.SubagentLock) string {
	snapshot, err := binding.ActiveBranch(lock.Repo, lock.Branch)
	ref, parseErr := vocab.ParseBranchRef(lock.Branch, true, "vocab")
	if err != nil || parseErr != nil || snapshot.TargetRef != ref {
		return ""
	}
	return strings.TrimSpace(snapshot.Contract.Gate)
}

func samePathForms(a, b string) bool {
	left, errA := PathForms(a)
	right, errB := PathForms(b)
	slices.Sort(left)
	slices.Sort(right)
	return errA == nil && errB == nil && slices.Equal(left, right)
}

func plainSegment(cmd ShellCommand) bool {
	return cmd.Literal && cmd.Assignments == 0 && len(cmd.Redirects) == 0
}

func leadingCD(cmd ShellCommand) bool {
	return plainSegment(cmd) && cmd.Separator == "&&" && len(cmd.Words) == 2 && cmd.Words[0] == "cd" && !strings.HasPrefix(cmd.Words[1], "-")
}

func disallowedSeparator(cmd ShellCommand) bool {
	switch cmd.Separator {
	case "&&", "|", "(", ")", "":
		return false
	}
	return true
}

func leadingGitDirectory(cmd ShellCommand) (string, ShellCommand) {
	if !plainSegment(cmd) || cmd.Separator != "" || len(cmd.Words) == 0 || cmd.Words[0] != "git" {
		return "", cmd
	}
	sub, tail, options := GitInvocation(cmd.Words[1:])
	overrides := GitOverrides(options)
	if len(overrides) == 0 || overrides[0].Directory() == nil || *overrides[0].Directory() == "" {
		return "", cmd
	}
	first := overrides[0]
	cmd.Words = append([]string{"git"}, options[:first.Index]...)
	cmd.Words = append(cmd.Words, options[first.End():]...)
	if sub != "" {
		cmd.Words = append(cmd.Words, sub)
		cmd.Words = append(cmd.Words, tail...)
	}
	return *first.Directory(), cmd
}

func resolveLeadShell(commands []ShellCommand, cwd string, paths ProtectedPaths, lock guard.SubagentLock, status guard.BranchWorktreeStatus, gate, source string) (leadShellScope, error) {
	bind := func(cmds []ShellCommand, target string) (leadShellScope, error) {
		if status.Registered && status.ChildWT != "" {
			inside, err := Contained(target, status.ChildWT, false)
			if err != nil {
				return leadShellScope{}, err
			}
			if inside {
				frozen := gate != "" && samePathForms(target, status.ChildWT) && strings.TrimSpace(string([]rune(source)[cmds[0].Span[0]:])) == gate
				return leadShellScope{cmds, target, status.ChildWT, "child_wt", frozen}, nil
			}
		}
		inside, err := Contained(target, lock.Repo, false)
		if inside {
			return leadShellScope{cmds, target, lock.Repo, "repo_readonly", false}, nil
		}
		return leadShellScope{}, err
	}
	var directory string
	var rest []ShellCommand
	if len(commands) >= 2 && leadingCD(commands[0]) {
		if slices.ContainsFunc(commands, disallowedSeparator) {
			return leadShellScope{}, nil
		}
		// The gate's own cd must be checked within the checkout.
		if status.Registered && samePathForms(cwd, status.ChildWT) && strings.TrimSpace(source) == gate {
			return bind(commands, cwd)
		}
		directory, rest = commands[0].Words[1], commands[1:]
	} else if len(commands) == 1 {
		dir, rewritten := leadingGitDirectory(commands[0])
		if dir != "" {
			directory, rest = dir, []ShellCommand{rewritten}
		}
	}
	if len(rest) > 0 {
		target, err := Absolute(directory, cwd, paths.Home)
		if err != nil {
			return leadShellScope{}, err
		}
		blocked, err := paths.Touches(target, TouchOptions{GitAdmin: true})
		if err != nil {
			return leadShellScope{}, err
		}
		if !blocked {
			if scope, err := bind(rest, target); err != nil || scope.Mode != "" {
				return scope, err
			}
		}
	}
	return bind(commands, cwd)
}

func leadCWDDenial(lock guard.SubagentLock, status guard.BranchWorktreeStatus, commands []ShellCommand) string {
	count := 0
	for _, cmd := range commands {
		if len(cmd.Words) > 0 {
			count++
		}
	}
	format := func(path string) string {
		if !shellSafe.MatchString(path) {
			path = "'" + strings.ReplaceAll(path, "'", "'\"'\"'") + "'"
		}
		example := "`cd " + path + " && ...`"
		if count <= 1 {
			example += " or `git -C " + path + " ...`"
		}
		return example
	}
	guidance := "For shell/Git commands"
	if count > 1 {
		guidance = "For chained Git/shell commands"
	}
	base := "Command working directory is outside the bound repository. " + guidance + ", use "
	if status.Registered {
		base = "Command working directory is outside the bound branch or its repository. " + guidance + ", use " + format(status.ChildWT) + " (writable), or "
	}
	return base + format(lock.Repo) + " (read-only). Invoke BBX CLI directly without `cd`."
}
