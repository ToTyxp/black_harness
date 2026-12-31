package securityguard

import (
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
)

type checkedSegment struct {
	ParsedSegment
	gitCWD              string
	safeOptions, writes bool
	pathRule            string
}

var heredocConsumers = flagSet("cat", "tee", "grep", "rg", "wc", "head", "tail", "sort", "uniq")

func unverifiableHeredoc(p ParsedSegment) bool {
	return slices.ContainsFunc(p.Segment.Tokens, ShellWord.Heredoc) && (!p.Segment.HeredocQuoted || !inSet(heredocConsumers, p.Program) || p.Segment.Separator == "|")
}

func rpcGitAdminDenied(cwd string, paths ProtectedPaths, policy *guard.TurnSandboxPolicy, writes bool) bool {
	route, err := traverseCheckout(cwd, policy.CWD)
	if err != nil || policy.GitDirAccess == "none" || route == nil || route.dangling {
		return true
	}
	protected := ProtectedPaths{Home: paths.Home, Roots: paths.Roots, ReadonlyRoots: paths.ReadonlyRoots}
	for start := range route.targets {
		for folder := start; ; folder = filepath.Dir(folder) {
			admin := filepath.Join(folder, ".git")
			if inside, err := Contained(admin, policy.CWD, false); err != nil || !inside {
				return true
			}
			if denied, err := protected.Touches(admin, TouchOptions{IncludeAncestors: true, Write: &writes}); err != nil || denied {
				return true
			}
			if info, err := os.Stat(admin); err == nil && info.Mode().IsRegular() {
				return true
			}
			if _, err := os.Lstat(filepath.Join(admin, "commondir")); err == nil {
				return true
			}
			if folder == policy.CWD || folder == filepath.Dir(folder) {
				break
			}
		}
	}
	return false
}

func confirmationReason(p checkedSegment, paths ProtectedPaths, opts ShellOptions) (string, error) {
	policy := guardpolicy.GetGuardPolicy().HostConfirmation
	if slices.Contains(policy.HostPrograms, p.Program) || slices.Contains(policy.ReleaseScripts, p.Program) {
		return p.Program, nil
	}
	if len(p.ShellArgv) > 0 {
		program, err := ProgramName(p.ShellArgv[0], p.CommandCWD, paths.Home)
		if err != nil {
			return "", err
		}
		if slices.Contains(policy.ReleaseScripts, program) {
			return program, nil
		}
	}
	if p.GitSubcommand == "push" {
		return "git push", nil
	}
	if !opts.Worker && p.Program == "git" && isDestructiveGit(p.GitSubcommand, p.GitArgs) && !isSafeFeatureMerge(p.ParsedSegment, p.gitCWD, opts.HeadUncertain) {
		if p.GitSubcommand == "commit" {
			return "git commit --amend", nil
		}
		return "git " + p.GitSubcommand, nil
	}
	sub := p.BBXSubcommand()
	if slices.Contains(policy.ForceAskBBX, sub) {
		return "bbx " + sub, nil
	}
	if len(p.Script) > 2 {
		if flag := ForceAskFlag(sub, p.Script[2:]); flag != "" {
			return "bbx " + sub + " " + flag, nil
		}
	}
	return "", nil
}

func commandPreflight(segment ShellCommand, cwd string, paths ProtectedPaths, opts ShellOptions) (checkedSegment, ShellCheck, error) {
	p := checkedSegment{pathRule: protectedPath}
	if paths.Turn != nil {
		p.pathRule = rpcOutside
	}
	words, dirs := VisibleExecution(segment)
	commandCWD := cwd
	var err error
	for _, dir := range dirs {
		commandCWD, err = Absolute(expandPathVariables(dir), commandCWD, paths.Home)
		if err != nil {
			return p, ShellCheck{}, err
		}
		reason, err := pathDenial(commandCWD, paths, opts.Boundary, opts.Worker, false, false, opts.BranchLeadMode == "child_wt")
		if err != nil || reason != "" {
			return p, ShellCheck{Denied: reason, Rule: p.pathRule}, err
		}
	}
	p.ParsedSegment, err = ParseSegment(segment, words, commandCWD, paths)
	if err != nil {
		return p, ShellCheck{}, err
	}
	if paths.Turn != nil {
		if decision := rpcCommandDenial(p.ParsedSegment, paths.Turn); decision.Denied != "" {
			return p, decision, nil
		}
	}
	if unverifiableHeredoc(p.ParsedSegment) {
		return p, ShellCheck{Denied: "Cannot verify an expanding, incomplete or executable here-document."}, nil
	}
	if p.BBX && (paths.RequireDirectBBX || p.BBXSubcommand() == "consult") {
		return p, ShellCheck{Denied: "Run BBX directly from the installed runtime as a separate command.", Rule: roleDenied}, nil
	}
	p.gitCWD, p.safeOptions, err = gitCWD(p.GitOptions, commandCWD, paths, opts.Boundary, opts.Worker, opts.Readonly)
	if err != nil {
		return p, ShellCheck{Denied: err.Error(), Rule: p.pathRule}, nil
	}
	confirm, err := confirmationReason(p, paths, opts)
	if err != nil {
		return p, ShellCheck{}, err
	}
	reason, err := pathDenial(cwd, paths, opts.Boundary, opts.Worker, false, false, opts.BranchLeadMode == "child_wt")
	if err != nil || reason != "" {
		return p, ShellCheck{Denied: reason, Rule: p.pathRule}, err
	}
	p.writes = writesFiles(p.ParsedSegment)
	if paths.Turn != nil {
		if p.Program == "git" && rpcGitAdminDenied(p.gitCWD, paths, paths.Turn, p.writes) {
			return p, ShellCheck{Denied: "Git metadata is outside the turn sandbox.", Rule: p.pathRule}, nil
		}
		if p.writes && len(paths.Turn.WritableRoots) == 0 {
			return p, ShellCheck{Denied: "Write outside the turn sandbox.", Rule: p.pathRule}, nil
		}
	}
	var result ShellCheck
	if confirm != "" {
		result.Confirm = []string{confirm}
	} else if slices.Contains(guardpolicy.GetGuardPolicy().HostConfirmation.AskBBX, p.BBXSubcommand()) {
		result.Ask = []string{"bbx " + p.BBXSubcommand()}
	}
	return p, result, nil
}

func cdLocations(p checkedSegment, cwd string, paths ProtectedPaths, opts ShellOptions) ([]string, string, error) {
	args := p.Args
	if len(args) > 0 && args[0] == "--" {
		args = args[1:]
	}
	if !p.Segment.Literal || len(args) > 1 || len(args) > 0 && strings.HasPrefix(args[0], "-") {
		if opts.Boundary != "" || opts.Readonly || paths.Turn != nil {
			return nil, "Working directory cannot be determined.", nil
		}
		locations := []string{cwd}
		for _, arg := range args {
			if strings.HasPrefix(arg, "-") {
				continue
			}
			candidates, err := PathCandidates(arg, p.CommandCWD, paths.Home)
			if err != nil {
				return nil, "", err
			}
			for _, candidate := range candidates {
				touches, err := paths.TouchesSliceWorktree(candidate, true)
				if err != nil {
					return nil, "", err
				}
				if touches {
					locations = append(locations, candidate)
				}
			}
		}
		return locations, "", nil
	}
	operand := "~"
	if len(args) > 0 {
		operand = args[0]
	}
	target, err := Absolute(operand, p.CommandCWD, paths.Home)
	if err != nil {
		return nil, "", err
	}
	reason, err := pathDenial(target, paths, opts.Boundary, opts.Worker, false, false, opts.BranchLeadMode == "child_wt")
	if err != nil || reason != "" {
		return nil, reason, err
	}
	if !opts.Worker {
		target = filepath.Clean(target)
	}
	return []string{target}, "", nil
}
