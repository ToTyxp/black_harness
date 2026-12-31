package securityguard

import (
	"errors"
	"slices"
	"strings"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
)

const (
	untrustedRule = "guard:host.untrusted"
	spawnDenied   = "guard:host.subagent_role_denied"
)

func isMoveTool(name string) bool {
	switch name {
	case "move_file", "rename_file", "move_directory", "rename_directory":
		return true
	}
	return false
}

func directoryMutation(name string) bool {
	switch name {
	case "delete_directory", "delete_file", "remove_directory", "remove_file":
		return true
	}
	return isMoveTool(name)
}

func fileEdit(name string) bool {
	switch name {
	case "apply_patch", "copy_file", "create_directory", "create_file", "edit_file", "multi_replace_file_content", "replace_file_content", "write_file", "write_to_file":
		return true
	}
	return directoryMutation(name)
}

func fileRead(name string) bool {
	switch name {
	case "find_by_name", "grep_search", "list_dir", "read_file", "view_code_item", "view_file", "view_file_outline":
		return true
	}
	return false
}

func spawnTool(name string) bool {
	return name == "invoke_subagent" || name == "define_subagent" || name == "manage_subagents" || name == "run_workflow"
}

func deputyTool(name string) bool {
	switch name {
	case "edit_file", "write_file", "run_command", "manage_task", "send_message":
		return true
	}
	return fileRead(name)
}

func pathKey(key string) bool {
	switch strings.ReplaceAll(key, "_", "") {
	case "absolutepath", "directorypath", "file", "filepath", "filepaths", "path", "paths", "searchdirectory", "searchpath", "searchpaths", "targetfile", "sourcepath", "destinationpath", "targetpath", "oldpath", "newpath", "source", "destination":
		return true
	}
	return false
}

func toolPaths(args map[string]any, cwd, home string, requireTargets bool) ([]string, error) {
	var targets []string
	for key, value := range args {
		if !pathKey(key) {
			continue
		}
		values, ok := value.([]any)
		if !ok {
			values = []any{value}
		}
		for _, item := range values {
			path, ok := item.(string)
			if !ok || requireTargets && strings.TrimSpace(path) == "" {
				return nil, errors.New("Malformed tool path")
			}
			if path != "" {
				target, err := Absolute(path, cwd, home)
				if err != nil {
					return nil, err
				}
				targets = append(targets, target)
			}
		}
	}
	return targets, nil
}

func unknownBBXTool(req guard.HostToolRequest) bool {
	server := ""
	switch {
	case req.ToolName == "call_mcp_tool":
		raw, ok := req.Args["ServerName"]
		if !ok {
			raw = req.Args["serverName"]
		}
		server, _ = raw.(string)
	case strings.HasPrefix(req.ToolName, mcp.ToolPrefix):
		return true
	default:
		if cut := strings.LastIndex(req.ToolName, "_"+mcp.ToolPrefix); cut >= 0 {
			server = req.ToolName[:cut]
		}
	}
	return slices.Contains(mcp.PluginServerNames(), server) || strings.HasSuffix(server, "_"+mcp.ServerKey)
}

func invokeSpecs(args map[string]any) []map[string]any {
	var specs []map[string]any
	_, named := args["TypeName"]
	_, prompt := args["Prompt"]
	raw, group := args["Subagents"]
	if named || prompt || !group {
		specs = append(specs, args)
	}
	items, _ := raw.([]any)
	for _, item := range items {
		if spec, ok := item.(map[string]any); ok {
			specs = append(specs, spec)
		}
	}
	return specs
}

func firstLine(text string) string {
	if end := strings.IndexAny(text, "\n\r\v\f\x1c\x1d\x1e\u0085\u2028\u2029"); end >= 0 {
		return text[:end]
	}
	return text
}

func launchDenial(args map[string]any, id guard.SessionIdentity) string {
	for _, spec := range invokeSpecs(args) {
		raw, _ := spec["TypeName"].(string)
		agent := strings.ToLower(strings.TrimSpace(raw))
		if agent != lead.SquadAgent && agent != lead.DeputyAgent && agent != lead.RelayAgent {
			continue
		}
		if id.Kind != guard.AuthCoordinator {
			return "Host subagents cannot invoke BBX orchestration agents."
		}
		if agent != lead.SquadAgent {
			return "Coordinator cannot directly invoke " + agent + "."
		}
		prompt, _ := spec["Prompt"].(string)
		lock := parseLockIdentity(firstLine(prompt)).Lock
		if lock == nil || lock.Role != guard.RoleSquadLead {
			return "Launching bbx-squad-lead requires a valid [SUBAGENT_LOCK role=squad_lead ...] header."
		}
	}
	return ""
}

type hostTool struct {
	name        string
	lockedSpawn bool
	command     string
	values      map[string]any
}

func (tool hostTool) handlesFilesOrShell() bool {
	return fileEdit(tool.name) || tool.name == "run_command"
}

// Routing may deny a request, but never replaces the per-tool binding and path checks.
func routeHostTool(req guard.HostToolRequest, id guard.SessionIdentity) (hostTool, *guard.GuardVerdict, error) {
	tool := hostTool{name: strings.ToLower(req.ToolName)}
	reject := func(reason, rule string) (hostTool, *guard.GuardVerdict, error) {
		denied := hostDenial(reason, rule)
		return hostTool{}, &denied, nil
	}
	if id.Kind == guard.AuthUntrusted && (tool.handlesFilesOrShell() || spawnTool(tool.name)) {
		return reject("Tool requires an authenticated session.", untrustedRule)
	}
	if tool.name == "apply_patch" || tool.name == "applypatch" {
		return reject("File patch requests require the RPC approval policy.", invalidRequest)
	}
	if id.Lock != nil && spawnTool(tool.name) {
		tool.lockedSpawn = true
		return tool, nil, nil
	}
	if tool.name == "invoke_subagent" && (id.Kind == guard.AuthCoordinator || id.Kind == guard.AuthSubagent) {
		if reason := launchDenial(req.Args, id); reason != "" {
			return reject(reason, spawnDenied)
		}
	}
	var err error
	tool.command, tool.values, err = mcp.NormalizeHostTool(req.ToolName, req.Args)
	if err != nil {
		return hostTool{}, nil, err
	}
	if tool.command != "" {
		if id.Kind == guard.AuthUntrusted {
			return reject("BBX MCP operations require the coordinator.", untrustedRule)
		}
	} else if id.Lock != nil && id.Lock.Role == guard.RoleDeputy && !deputyTool(tool.name) {
		return reject("Tool unavailable to deputies.", "guard:deputy.tool_denied")
	} else if unknownBBXTool(req) {
		return reject("Unknown or malformed BBX MCP tool.", invalidRequest)
	}
	return tool, nil, nil
}
