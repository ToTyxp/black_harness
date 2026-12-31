package securityguard

import (
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
)

var (
	patchTarget = regexp.MustCompile(`^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$`)
	patchBreak  = regexp.MustCompile(`\r\n|[\n\r\v\f\x1c-\x1e\x{85}\x{2028}\x{2029}]`)
)

func invalidCodex() guard.GuardVerdict {
	return hostDenial("Cannot verify Codex tool arguments or active BBX branch.", invalidRequest)
}

func codexCommand(req guard.HostToolRequest, paths ProtectedPaths) (command string, cwd string, denial *guard.GuardVerdict) {
	raw, ok := req.Args["command"].(string)
	if !ok || strings.TrimSpace(raw) == "" || strings.ContainsRune(raw, 0) {
		v := hostDenial("Invalid Codex command.", invalidRequest)
		return "", "", &v
	}
	base := "."
	for _, key := range []string{"cwd", "workdir"} {
		if arg := req.Args[key]; arg != nil && arg != "" {
			s, ok := arg.(string)
			if !ok {
				v := invalidCodex()
				return "", "", &v
			}
			base = s
			break
		}
	}
	target, err := Absolute(base, req.CWD, paths.Home)
	if err != nil {
		v := invalidCodex()
		return "", "", &v
	}
	blocked, err := paths.Touches(target, TouchOptions{})
	if err != nil {
		v := invalidCodex()
		return "", "", &v
	}
	if blocked {
		v := hostDenial("Protected Codex working directory.", "")
		return "", "", &v
	}
	return raw, target, nil
}

// Each move has two independently checked paths. An unrecognized patch record
// cannot be treated as content belonging to a previously checked target.
func inspectCodexPatch(command, cwd string, paths ProtectedPaths) guard.GuardVerdict {
	lines := patchBreak.Split(strings.TrimSpace(command), -1)
	if len(lines) < 2 || lines[0] != "*** Begin Patch" || lines[len(lines)-1] != "*** End Patch" {
		return hostDenial("Unrecognized Codex patch.", invalidRequest)
	}
	seen := false
	for _, line := range lines[1 : len(lines)-1] {
		if !strings.HasPrefix(line, "***") || line == "*** End of File" {
			continue
		}
		match := patchTarget.FindStringSubmatch(line)
		if match == nil || strings.TrimSpace(match[1]) == "" {
			return hostDenial("Unrecognized Codex patch target.", invalidRequest)
		}
		seen = true
		target, err := Absolute(strings.TrimSpace(match[1]), cwd, paths.Home)
		if err != nil {
			return invalidCodex()
		}
		if reason, err := codexPatchDenial(target, paths); err != nil {
			return invalidCodex()
		} else if reason != "" {
			return hostDenial(reason, "")
		}
	}
	if !seen {
		return hostDenial("Missing patch targets.", invalidRequest)
	}
	return guard.GuardVerdict{Action: guard.VerdictAbstain}
}

func codexPatchDenial(target string, paths ProtectedPaths) (string, error) {
	if denied, err := paths.Touches(target, TouchOptions{IncludeAncestors: true, GitAdmin: true}); denied || err != nil {
		return "Patch touches a protected path.", err
	}
	slice, err := paths.TouchesSliceWorktree(target, false)
	if slice {
		return SliceWorktreeWriteDeny, err
	}
	return "", err
}

func codexBBXRoleDenied(command string, child bool) bool {
	return command == "consult" || child && !slices.Contains(guardpolicy.GetGuardPolicy().HostRoles.CodexSubagentBBX, command)
}

const codexRootRequired = "BBX dispatch and delivery require the Codex root session."

func inspectCodexMCP(tool string, args map[string]any) (string, map[string]any, *guard.GuardVerdict) {
	if tail, present := strings.CutPrefix(tool, "mcp__"); present {
		server, name, _ := strings.Cut(tail, "__")
		if (slices.Contains(mcp.PluginServerNames(), server) || strings.HasSuffix(server, "_"+mcp.ServerKey)) && !strings.HasPrefix(name, mcp.ToolPrefix) {
			v := hostDenial("Malformed BBX MCP invocation.", invalidRequest)
			return "", nil, &v
		}
		tool = name
	}
	command, values, err := mcp.NormalizeHostTool(tool, args)
	if err == nil && command == "" {
		v := guard.GuardVerdict{Action: guard.VerdictAbstain}
		if strings.HasPrefix(tool, mcp.ToolPrefix) {
			v = hostDenial("Unknown BBX MCP tool.", invalidRequest)
		}
		return "", nil, &v
	}
	if err == nil {
		_, _, err = mcp.ArgsToCLI(command, values, nil)
	}
	if err != nil {
		v := invalidCodex()
		return "", nil, &v
	}
	return command, values, nil
}
