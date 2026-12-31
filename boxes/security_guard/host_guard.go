package securityguard

import (
	"errors"
	"os"
	"slices"
	"strings"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const deputyMismatch = "guard:deputy.binding_mismatch"

type hostContext struct {
	req      guard.HostToolRequest
	identity guard.SessionIdentity
	binding  guard.BranchBindingLookup
	status   *guard.BranchWorktreeStatus
	paths    ProtectedPaths
}

func bbxPayloadDenial(command string, args map[string]any, cwd string, paths ProtectedPaths, lead bool) (string, error) {
	if reason, err := bbxPathDenial(command, args, cwd, paths, nil, lead, false); err != nil || reason != "" {
		return reason, err
	}
	repo := cwd
	if raw, _ := args["repo"].(string); raw != "" {
		// bbxPathDenial already validated the repository operand.
		repo, _ = Absolute(raw, cwd, paths.Home)
	}
	for _, cmd := range mcp.VerifyCommands(command, args) {
		if ValidateVerifyCommand(cmd, repo) != nil {
			return "BBX verification command is disallowed.", nil
		}
	}
	return "", nil
}

func (h hostContext) boundBBX(command string, args map[string]any, cwd string) (*guard.GuardVerdict, error) {
	if h.status == nil {
		return denyTool("Missing branch binding.", branchProtect), nil
	}
	lock, status := *h.identity.Lock, *h.status
	if reason, err := checkBranchBBX(command, args, cwd, h.paths, lock, h.binding, h.req, status); reason != "" || err != nil {
		rule := branchProtect
		if lock.Role == guard.RoleDeputy {
			rule = deputyMismatch
		}
		return denyTool(reason, rule), err
	}
	if lock.Role == guard.RoleSquadLead {
		switch command {
		case "review":
			if !status.Registered {
				return denyTool("Missing registered branch binding.", branchProtect), nil
			}
			if status.BaseRef != vocab.MainRef {
				return denyTool("Formal review requires a main-based branch.", roleDenied), nil
			}
		case "delegate", "merge-branch":
			if !leadDelegationAllowed(command, args, lock, status, h.binding) {
				return denyTool("Operation requires an owned delegation.", roleDenied), nil
			}
		}
	}
	return nil, nil
}

func (h hostContext) bbx(command string, args map[string]any, cwd string) (guard.GuardVerdict, error) {
	if denied := bbxRoleDenial(command, args, h.identity); denied != nil {
		return *denied, nil
	}
	lock := h.identity.Lock
	deputy := lock != nil && lock.Role == guard.RoleDeputy
	if h.identity.Kind != guard.AuthSubagent && reservedBranch(command, args, deputy) {
		return hostDenial("Reserved delegation branch.", branchProtect), nil
	}
	if reason, err := bbxPayloadDenial(command, args, cwd, h.paths, lock != nil); reason != "" || err != nil {
		return hostDenial(reason, ""), err
	}
	allowed := guard.GuardVerdict{Action: guard.VerdictAllow}
	if h.identity.Kind == guard.AuthSubagent {
		return allowed, nil
	}
	if command == "submit" || command == "update-spec" {
		var inherited []string
		if lock != nil && h.status != nil {
			var err error
			inherited, err = effectiveProtect(*lock, *h.status)
			if err != nil {
				return guard.GuardVerdict{}, err
			}
		}
		if denied := inlineEditDenial(args, inherited, deputy); denied != nil {
			return *denied, nil
		}
	}
	if lock != nil {
		if denied, err := h.boundBBX(command, args, cwd); denied != nil {
			return *denied, err
		}
	}
	if command == "submit" {
		if denial, err := submitDenial(args, lock, h.status); denial != nil || err != nil {
			if err != nil {
				return guard.GuardVerdict{}, err
			}
			return *denial, nil
		}
	}
	if lock == nil {
		if decision := bbxConfirmation(command, args, false); decision != nil {
			return *decision, nil
		}
		roles := guardpolicy.GetGuardPolicy().HostRoles
		if !slices.Contains(roles.SquadLeadBBX, command) && !slices.Contains(roles.CoordinatorExtraBBX, command) {
			return hostDenial("Coordinator cannot execute this BBX command.", roleDenied), nil
		}
	}
	return allowed, nil
}

func hostShellResult(check ShellCheck, locked bool) guard.GuardVerdict {
	if check.Denied != "" {
		rule := check.Rule
		if rule == "" && locked {
			rule = branchProtect
		}
		return hostDenial(check.Denied, rule)
	}
	if len(check.Confirm) > 0 {
		return guard.GuardVerdict{Action: guard.VerdictForceAsk, Reason: confirmationMessage("Operation requires host confirmation", check.Confirm), Rule: confirmCommand}
	}
	if len(check.Ask) > 0 {
		return guard.GuardVerdict{Action: guard.VerdictAsk, Reason: confirmationMessage("BBX operation requires host confirmation", check.Ask), Rule: confirmCommand}
	}
	if locked {
		return guard.GuardVerdict{Action: guard.VerdictAllow}
	}
	return guard.GuardVerdict{Action: guard.VerdictAbstain}
}

func (h hostContext) shell(source, cwd string) (guard.GuardVerdict, error) {
	if strings.TrimSpace(source) == "" || strings.ContainsRune(source, 0) {
		return hostDenial("Shell command is missing or malformed.", invalidRequest), nil
	}
	commands := SplitCommands(source, h.paths.Home)
	inv, err := ParseInvocation(commands, cwd, h.paths.Home)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	if inv != nil && inv.Trusted && !inv.Prefixed {
		if inv.Parsed == nil {
			return hostDenial("Invalid BBX subcommand or arguments.", invalidRequest), nil
		}
		return h.directBBX(*inv, cwd)
	}
	lock := h.identity.Lock
	var opts ShellOptions
	if lock != nil {
		if h.status == nil || h.binding == nil {
			return hostDenial("Missing branch binding.", branchProtect), nil
		}
		gate := sourceGate(h.binding, *lock)
		scope, err := resolveLeadShell(commands, cwd, h.paths, *lock, *h.status, gate, source)
		if err != nil || scope.Mode == "" {
			return hostDenial(leadCWDDenial(*lock, *h.status, commands), branchProtect), err
		}
		commands, cwd = scope.Commands, scope.CWD
		opts = ShellOptions{Boundary: scope.Boundary, Worker: true, FrozenGate: scope.Frozen, BranchLeadMode: scope.Mode, BranchBaseRef: h.status.BaseRef}
		opts.BranchScope, err = writeScope(*lock, *h.status)
		if err != nil {
			return guard.GuardVerdict{}, err
		}
	}
	check, err := InspectShell(commands, cwd, h.paths, opts)
	return hostShellResult(check, lock != nil), err
}

func (h hostContext) directBBX(inv BBXInvocation, cwd string) (guard.GuardVerdict, error) {
	args, err := inlineCLIArgs(*inv.Parsed, inv.RepoOperand)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	for _, entry := range inv.EntryPaths {
		if hit, err := h.paths.Touches(entry, TouchOptions{}); hit || err != nil {
			return hostDenial("BBX command touches a protected path.", ""), err
		}
	}
	return h.bbx(inv.Parsed.Subcommand, args, cwd)
}

func (h hostContext) localTool(tool hostTool, base string) (guard.GuardVerdict, error) {
	args := make(map[string]any, len(h.req.Args))
	for key, value := range h.req.Args {
		args[strings.ToLower(key)] = value
	}
	dir := "."
	if raw := args["cwd"]; raw != nil && raw != "" {
		var ok bool
		if dir, ok = raw.(string); !ok {
			return guard.GuardVerdict{}, errors.New("malformed cwd")
		}
	}
	cwd, err := Absolute(dir, base, h.paths.Home)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	lock := h.identity.Lock
	writes := fileEdit(tool.name)
	targets, err := toolPaths(args, cwd, h.paths.Home, lock != nil && writes)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	if hit, err := h.paths.Touches(cwd, TouchOptions{IncludeAncestors: writes && len(targets) == 0}); hit || err != nil {
		return hostDenial("Tool touches a protected path.", ""), err
	}
	for _, target := range targets {
		if hit, err := h.paths.Touches(target, TouchOptions{IncludeAncestors: writes}); hit || err != nil {
			return hostDenial("Tool touches a protected path.", ""), err
		}
	}
	if writes {
		return editTool(tool.name, args, cwd, h.paths, targets, lock, h.status)
	}
	if tool.name == "run_command" {
		for _, key := range []string{"commandline", "command_line", "command"} {
			if raw, ok := args[key]; ok {
				command, ok := raw.(string)
				if !ok {
					return guard.GuardVerdict{}, errors.New("invalid command")
				}
				return h.shell(command, cwd)
			}
		}
		return h.shell("", cwd)
	}
	if h.identity.Kind != guard.AuthUntrusted && (fileRead(tool.name) || lock != nil && (tool.name == "send_message" || tool.name == "manage_task")) {
		return guard.GuardVerdict{Action: guard.VerdictAllow}, nil
	}
	return guard.GuardVerdict{Action: guard.VerdictAbstain}, nil
}

func (h hostContext) dispatch(home string) (guard.GuardVerdict, error) {
	if relay := RelayDecision(h.req, h.identity, h.binding); relay != nil {
		return *relay, nil
	}
	tool, denial, err := routeHostTool(h.req, h.identity)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	if denial != nil {
		return *denial, nil
	}
	lock := h.identity.Lock
	if tool.lockedSpawn {
		return lockedSpawn(h.req, *lock, h.binding), nil
	}
	if lock != nil && h.status == nil && (tool.command != "" || tool.handlesFilesOrShell()) {
		status, err := branchStatus(h.binding, lock.Repo, lock.Branch)
		if err != nil {
			return guard.GuardVerdict{}, err
		}
		if status.DelegationID != "" {
			return hostDenial("Deputy branch requires a deputy lock.", roleDenied), nil
		}
		h.status = &status
	}
	role := h.identity.Kind
	if role == guard.AuthUntrusted {
		role = guard.AuthLocked
	}
	h.paths, err = ProtectedPathsForHost(home, string(role))
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	if role == guard.AuthSubagent {
		h.paths.Scratch = sessionScratch(h.req, home, true)
	}
	base, err := Absolute(firstHostDirectory(h.req), runtimeenv.ResolvePath("."), home)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	if tool.command == "" {
		return h.localTool(tool, base)
	}
	if _, _, err := mcp.ArgsToCLI(tool.command, tool.values, nil); err != nil {
		return guard.GuardVerdict{}, err
	}
	if hit, err := h.paths.Touches(base, TouchOptions{}); hit || err != nil {
		return hostDenial("BBX MCP operation touches a protected path.", ""), err
	}
	return h.bbx(tool.command, tool.values, base)
}

func firstHostDirectory(req guard.HostToolRequest) string {
	if req.CWD != "" {
		return req.CWD
	}
	if req.Workspace != "" {
		return req.Workspace
	}
	return "."
}

// EvaluateHostTool translates malformed host data and lookup failures to
// denials with the original identity, before any host operation can run.
func EvaluateHostTool(req guard.HostToolRequest, binding guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	h := hostContext{req: req, binding: binding, identity: Authenticate(req)}
	if lock := h.identity.Lock; lock != nil && lock.Role == guard.RoleDeputy {
		status, err := deputyStatus(binding, *lock)
		if err != nil {
			rule := deputyMismatch
			if errors.Is(err, os.ErrPermission) {
				rule = "guard:deputy.revoked"
			}
			return guard.GuardVerdict{Action: guard.VerdictDeny, Rule: rule, Reason: err.Error(), Identity: &h.identity}, nil
		}
		h.status = &status
	}
	verdict, err := h.dispatch(runtimeenv.ResolveHostHome(nil))
	if err != nil {
		reason := "Tool paths or arguments cannot be verified."
		var domain *vocab.BbxError
		if errors.As(err, &domain) {
			reason = domain.Error()
		}
		verdict = hostDenial(reason, invalidRequest)
	}
	verdict.Identity = &h.identity
	return verdict, nil
}
