package securityguard

import (
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type shellInspection struct {
	paths ProtectedPaths
	opts  ShellOptions
}

func (s shellInspection) variants(commands []ShellCommand) ([][]BindingVariant, error) {
	if s.opts.RPCPolicy != nil {
		return BoundSegments(commands, s.paths.Home, s.opts.RPCPolicy.EnvSet)
	}
	if !s.opts.Worker {
		return BoundSegments(commands, s.paths.Home, nil)
	}
	result := make([][]BindingVariant, len(commands))
	for i, cmd := range commands {
		result[i] = []BindingVariant{{Command: cmd}}
	}
	return result, nil
}

func (s shellInspection) mutationState(variants [][]BindingVariant, cwd string) (bool, map[int]bool, error) {
	uncertain := s.opts.HeadUncertain
	shells := map[int]bool{}
	if !s.opts.Worker {
		for i, group := range variants {
			for _, v := range group {
				mutates, opaque, err := mutatesGitHeadOrEnv(v.Command, cwd, s.paths, v.AssignmentExport)
				if err != nil {
					return false, nil, err
				}
				uncertain = uncertain || mutates
				if opaque {
					shells[i] = true
				}
			}
		}
	}
	return uncertain, shells, nil
}

func (s shellInspection) branchCheck(p checkedSegment) ShellCheck {
	ctx := BranchCommand{Boundary: s.opts.Boundary, Paths: s.paths, Mode: s.opts.BranchLeadMode, Scope: s.opts.BranchScope, BaseRef: s.opts.BranchBaseRef, Writes: p.writes}
	reason, handler := branchProgramCheck(p.ParsedSegment, ctx, s.opts.FrozenGate)
	if handler {
		var err error
		if p.Program == "git" {
			reason, err = BranchGitDenial(p.ParsedSegment, ctx)
		} else {
			reason, err = BranchFileDenial(p.ParsedSegment, ctx)
		}
		if err != nil {
			reason = err.Error()
		}
	}
	if reason != "" {
		return branchDenial(reason, ctx.Scope)
	}
	return ShellCheck{}
}

func (s shellInspection) rpcTargets(p checkedSegment) ShellCheck {
	invalid := ShellCheck{Denied: "Cannot verify file command targets.", Rule: rpcEscalation}
	targets, err := branchWriteTargets(p.Program, p.Args, p.CommandCWD, s.opts.Boundary, s.paths, nil)
	if err != nil {
		return invalid
	}
	for _, target := range targets {
		hit, err := s.paths.Touches(target.Path, TouchOptions{IncludeAncestors: true})
		if err != nil {
			return invalid
		}
		if hit {
			return ShellCheck{Denied: "File command leaves the turn sandbox.", Rule: p.pathRule}
		}
	}
	return ShellCheck{}
}

func (s shellInspection) pathDenials(p checkedSegment, cwd string, export, chained bool) (ShellCheck, error) {
	opts, paths := s.opts, s.paths
	child := opts.BranchLeadMode == "child_wt"
	limit := guardpolicy.GetGuardPolicy().Limits.NestedShellMaxDepth
	sliceWrite := paths.ProtectSliceWorktrees && p.Program != "" && p.Program != "cd" && p.Program != "cp" && !export &&
		!(p.NestedShell() && opts.Depth < limit) && !sliceReadonly(p.ParsedSegment, p.writes, p.safeOptions)
	if paths.Turn == nil || !p.NestedShell() {
		reason, err := operandDenial(p.ParsedSegment, cwd, p.gitCWD, paths, opts.Boundary, opts.Worker, p.writes, sliceWrite, child, opts.BranchScope, chained)
		if child && (reason == branchGlobDeny || reason == outsideAllow) {
			return branchDenial(reason, opts.BranchScope), err
		}
		if err != nil || reason != "" {
			return ShellCheck{Denied: reason, Rule: p.pathRule}, err
		}
	}
	if _, write := childWriteFlags[p.Program]; paths.Turn != nil && write {
		if result := s.rpcTargets(p); result.Denied != "" {
			return result, nil
		}
	}
	reason, err := redirectDenial(p.Segment, cwd, paths, opts.Boundary, opts.Worker, opts.Readonly, opts.BranchLeadMode, opts.BranchScope)
	if reason == branchGlobDeny || reason == outsideAllow {
		return branchDenial(reason, opts.BranchScope), err
	}
	return ShellCheck{Denied: reason, Rule: p.pathRule}, err
}

func (s shellInspection) nestedCheck(p checkedSegment) (ShellCheck, error) {
	opts := s.opts
	if opts.Depth >= guardpolicy.GetGuardPolicy().Limits.NestedShellMaxDepth {
		if opts.Worker {
			return ShellCheck{Denied: "Nested shell evaluation exceeds inspection depth."}, nil
		}
		return ShellCheck{Confirm: []string{"nested shell depth"}}, nil
	}
	opts.Depth++
	return InspectShell(SplitCommands(p.Args[1], s.paths.Home), p.CommandCWD, s.paths, opts)
}

func (s shellInspection) inspect(v BindingVariant, cwd string, chained bool) (ShellCheck, []string, error) {
	p, result, err := commandPreflight(v.Command, cwd, s.paths, s.opts)
	if err != nil || result.Denied != "" {
		return result, nil, err
	}
	if s.opts.BranchLeadMode != "" {
		if check := s.branchCheck(p); check.Denied != "" {
			return check, nil, nil
		}
	}
	if check, err := s.pathDenials(p, cwd, v.AssignmentExport, chained); err != nil || check.Denied != "" {
		return check, nil, err
	}
	if p.NestedShell() {
		nested, err := s.nestedCheck(p)
		if err != nil || nested.Denied != "" {
			return nested, nil, err
		}
		result.include(nested)
	}
	if s.opts.Worker {
		if reason := workerDenial(p.ParsedSegment, s.paths, s.opts.Boundary, s.opts.Readonly, p.writes, len(result.Confirm)+len(result.Ask) > 0); reason != "" {
			return ShellCheck{Denied: reason}, nil, nil
		}
	}
	if p.Program == "cd" {
		dirs, reason, err := cdLocations(p, cwd, s.paths, s.opts)
		if err != nil || reason != "" {
			rule := p.pathRule
			if reason == "Working directory cannot be determined." {
				rule = ""
			}
			return ShellCheck{Denied: reason, Rule: rule}, nil, err
		}
		return result, dirs, nil
	}
	return result, []string{cwd}, nil
}

// InspectShell evaluates all visible commands in all possible working
// directories. A denial always takes precedence over a confirmation.
func InspectShell(commands []ShellCommand, cwd string, paths ProtectedPaths, opts ShellOptions) (ShellCheck, error) {
	if opts.RPCPolicy != nil {
		opts.Worker = true
		opts.Readonly = len(opts.RPCPolicy.WritableRoots) == 0
		if paths.Turn != opts.RPCPolicy {
			var err error
			paths, err = ProtectedPathsForTurn(paths.Home, *opts.RPCPolicy)
			if err != nil {
				return ShellCheck{}, err
			}
			opts.RPCPolicy = paths.Turn
		}
	}
	if opts.BranchBaseRef == "" {
		opts.BranchBaseRef = vocab.MainRef
	}
	if opts.BranchLeadMode == "child_wt" {
		if check := branchSequenceDenial(commands, opts.BranchScope); check.Denied != "" {
			return check, nil
		}
	}
	s := shellInspection{paths, opts}
	visible, err := s.variants(commands)
	if err != nil {
		return ShellCheck{Denied: err.Error()}, nil
	}
	uncertain, shells, err := s.mutationState(visible, cwd)
	if err != nil {
		return ShellCheck{}, err
	}
	chain := newShellChain(commands, cwd, opts)
	return s.walk(commands, visible, chain, uncertain, shells)
}

func (s shellInspection) walk(commands []ShellCommand, visible [][]BindingVariant, chain shellChain, uncertain bool, shells map[int]bool) (ShellCheck, error) {
	var result ShellCheck
	for i, group := range visible {
		s.opts.HeadUncertain = uncertain || len(shells) > 1 || len(shells) == 1 && !shells[i]
		locations, err := chain.ordered(s.paths)
		if err != nil {
			return ShellCheck{}, err
		}
		destinations := flagSet()
		for _, dir := range locations {
			for _, variant := range group {
				check, dirs, err := s.inspect(variant, dir, chain.chainedWrites)
				if err != nil || check.Denied != "" {
					return check, err
				}
				result.include(check)
				for _, dir := range dirs {
					destinations[dir] = struct{}{}
				}
			}
		}
		if reason := chain.advance(i, commands[i], destinations); reason != "" {
			return ShellCheck{Denied: reason}, nil
		}
	}
	if reason := chain.finish(); reason != "" {
		return ShellCheck{Denied: reason}, nil
	}
	return result, nil
}

func verificationReason(command, cwd, home string) (string, error) {
	const malformed = "Verification command is missing or malformed."
	if strings.TrimSpace(command) == "" || strings.ContainsRune(command, 0) {
		return malformed, nil
	}
	location, err := Absolute(cwd, runtimeenv.ResolvePath("."), home)
	if err != nil {
		return "", err
	}
	paths, err := ProtectedPathsForHost(home, "locked")
	if err != nil {
		return "", err
	}
	paths.Checkout = location
	parts := SplitCommands(command, home)
	for _, part := range parts {
		if len(part.Words)+len(part.Redirects) == 0 {
			continue
		}
		check, err := InspectShell(parts, location, paths, ShellOptions{Worker: true})
		if check.Denied != "" || err != nil {
			return check.Denied, err
		}
		return "", nil
	}
	return malformed, nil
}

func ValidateVerifyCommand(command, cwd string) *string {
	reason, err := verificationReason(command, cwd, runtimeenv.ResolveHostHome(nil))
	if err != nil {
		reason = "Verification command cannot be verified."
	}
	if reason == "" {
		return nil
	}
	return &reason
}
