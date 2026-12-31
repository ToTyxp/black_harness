package securityguard

import (
	"os"
	"path/filepath"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

type codexContext struct {
	paths     ProtectedPaths
	workspace string
	child     bool
	binding   guard.BranchBindingLookup
}

func (c codexContext) bbx(command string, args map[string]any, cwd string) guard.GuardVerdict {
	if codexBBXRoleDenied(command, c.child) {
		return hostDenial(codexRootRequired, roleDenied)
	}
	reason, err := bbxPayloadDenial(command, args, cwd, c.paths, false)
	if err != nil {
		return invalidCodex()
	}
	if reason != "" {
		return hostDenial(reason, "")
	}
	if reservedBranch(command, args, false) {
		return hostDenial("Reserved delegation branch.", branchProtect)
	}
	if requiresProject(command) {
		reason, err := projectDenial(command, args, cwd, c.paths.Home, c.workspace, c.binding)
		if err != nil {
			return invalidCodex()
		}
		if reason != "" {
			return hostDenial(reason, branchProtect)
		}
	}
	switch command {
	case "submit":
		// Without a deputy lock submitDenial represents malformed scopes as denials.
		if v, _ := submitDenial(args, nil, nil); v != nil {
			return *v
		}
	case "update-spec":
		if v := inlineEditDenial(args, nil, false); v != nil {
			return *v
		}
	}
	if v := bbxConfirmation(command, args, true); v != nil {
		return *v
	}
	return guard.GuardVerdict{Action: guard.VerdictAbstain}
}

func (c codexContext) direct(inv BBXInvocation, cwd, executable string) guard.GuardVerdict {
	denied := hostDenial("Use the current installed BBX runtime directly.", invalidRequest)
	if !inv.Trusted || inv.Prefixed || inv.Parsed == nil || len(inv.EntryPaths) == 0 || !filepath.IsAbs(executable) {
		return denied
	}
	for _, entry := range inv.EntryPaths {
		if hit, err := c.paths.Touches(entry, TouchOptions{}); hit || err != nil {
			return denied
		}
	}
	// The running project hook and bbx live together in this release's bin/.
	current := filepath.Join(filepath.Dir(runtimeenv.ResolvePath(executable)), "bbx")
	if runtimeenv.ResolvePath(inv.EntryPaths[len(inv.EntryPaths)-1]) != current {
		return denied
	}
	args, err := inlineCLIArgs(*inv.Parsed, inv.RepoOperand)
	if err != nil {
		return invalidCodex()
	}
	return c.bbx(inv.Parsed.Subcommand, args, cwd)
}

func (c codexContext) bash(source, cwd string) guard.GuardVerdict {
	commands := SplitCommands(source, c.paths.Home)
	direct, err := ParseInvocation(commands, cwd, c.paths.Home)
	if err != nil {
		return invalidCodex()
	}
	if direct != nil {
		executable, _ := os.Executable()
		return c.direct(*direct, cwd, executable)
	}
	check, err := InspectShell(commands, cwd, c.paths, ShellOptions{})
	if err != nil {
		return invalidCodex()
	}
	return codexShellResult(check)
}

func codexShellResult(check ShellCheck) guard.GuardVerdict {
	if check.Denied != "" {
		return hostDenial(check.Denied, check.Rule)
	}
	if len(check.Confirm) > 0 {
		return guard.GuardVerdict{Action: guard.VerdictForceAsk, Reason: confirmationMessage("Confirm command", check.Confirm), Rule: confirmCommand}
	}
	if len(check.Ask) > 0 {
		return guard.GuardVerdict{Action: guard.VerdictAsk, Reason: confirmationMessage("Confirm command", check.Ask), Rule: confirmCommand}
	}
	return guard.GuardVerdict{Action: guard.VerdictAbstain}
}

func (c codexContext) inspect(req guard.HostToolRequest) guard.GuardVerdict {
	if req.ToolName == "Bash" || req.ToolName == "apply_patch" {
		command, cwd, early := codexCommand(req, c.paths)
		if early != nil {
			return *early
		}
		if req.ToolName == "apply_patch" {
			return inspectCodexPatch(command, cwd, c.paths)
		}
		return c.bash(command, cwd)
	}
	name, args, early := inspectCodexMCP(req.ToolName, req.Args)
	if early != nil {
		return *early
	}
	return c.bbx(name, args, req.CWD)
}

// InspectCodexTool can only add restrictions. It neither authenticates
// an AGY session nor issues an allow verdict.
func InspectCodexTool(req guard.HostToolRequest, subagent bool, binding guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	return inspectCodexAt(req, subagent || req.Subagent, binding, runtimeenv.ResolveHostHome(nil)), nil
}

func inspectCodexAt(req guard.HostToolRequest, child bool, binding guard.BranchBindingLookup, home string) guard.GuardVerdict {
	role := "coordinator"
	if child {
		role = "subagent"
	}
	paths, err := ProtectedPathsForHost(home, role)
	if err != nil {
		return invalidCodex()
	}
	paths.RequireDirectBBX = true
	ctx := codexContext{paths: paths, workspace: req.Workspace, child: child, binding: binding}
	return ctx.inspect(req)
}
