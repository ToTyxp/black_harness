package securityguard

import (
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

func rpcInvalid() guard.RPCApprovalDecision {
	return guard.RPCApprovalDecision{Reason: "RPC approval arguments cannot be verified.", Rule: "guard:rpc.invalid_request"}
}
func rpcOutsideDecision() guard.RPCApprovalDecision {
	return guard.RPCApprovalDecision{Reason: "RPC request touches a protected or out-of-bounds path.", Rule: rpcOutside}
}
func rpcNetwork() guard.RPCApprovalDecision {
	return guard.RPCApprovalDecision{Reason: "Network access is disabled for this turn.", Rule: "guard:rpc.network_denied"}
}

func rpcPresent(value any) bool {
	v := reflect.ValueOf(value)
	switch v.Kind() {
	case reflect.Invalid:
		return false
	case reflect.Map, reflect.Slice, reflect.String:
		return v.Len() > 0
	default:
		return !v.IsZero()
	}
}

// JSON-decoded arrays and native Go argument slices have the same wire contract.
func rpcList(value any) ([]any, bool) {
	switch values := value.(type) {
	case []any:
		return values, true
	case []string:
		out := make([]any, len(values))
		for i, v := range values {
			out[i] = v
		}
		return out, true
	case []map[string]any:
		out := make([]any, len(values))
		for i, v := range values {
			out[i] = v
		}
		return out, true
	default:
		return nil, false
	}
}

func rpcPath(value any) (string, bool) {
	path, ok := value.(string)
	return path, ok && strings.TrimSpace(path) != "" && !strings.ContainsRune(path, 0)
}

var unquotedRPCWord = regexp.MustCompile(`^[a-zA-Z0-9_@%+=:,./-]+$`)

func rpcCommand(value any) (string, bool) {
	if s, ok := value.(string); ok {
		return s, true
	}
	args, ok := rpcList(value)
	if !ok || len(args) == 0 {
		return "", false
	}
	argv := make([]string, len(args))
	for i, arg := range args {
		s, ok := arg.(string)
		if !ok || i == 0 && strings.TrimSpace(s) == "" {
			return "", false
		}
		argv[i] = s
	}
	dir, base := filepath.Split(argv[0])
	if len(argv) == 3 && (dir == "" || dir == "/bin/" || dir == "/usr/bin/") && IsShell(base) && IsShellEval(argv[1]) {
		return argv[2], true
	}
	for i, word := range argv {
		if !unquotedRPCWord.MatchString(word) {
			argv[i] = "'" + strings.ReplaceAll(word, "'", "'\"'\"'") + "'"
		}
	}
	return strings.Join(argv, " "), true
}

type rpcAccess struct {
	path  string
	write bool
}

type rpcTargets struct {
	grants  []rpcAccess
	changes []string
}

func (r *rpcTargets) grant(raw any, write bool) bool {
	path, ok := rpcPath(raw)
	if ok {
		r.grants = append(r.grants, rpcAccess{path, write})
	}
	return ok
}

func (r *rpcTargets) fileChange(path any, value any) bool {
	name, ok := rpcPath(path)
	change, object := value.(map[string]any)
	if !ok || !object {
		return false
	}
	r.changes = append(r.changes, name)
	layers := []map[string]any{change}
	if kind, present := change["kind"]; present {
		switch v := kind.(type) {
		case string:
		case map[string]any:
			layers = append(layers, v)
		default:
			return false
		}
	}
	for _, fields := range layers {
		for _, key := range []string{"move_path", "movePath", "newPath", "oldPath"} {
			if fields[key] == nil {
				continue
			}
			path, ok := rpcPath(fields[key])
			if !ok {
				return false
			}
			r.changes = append(r.changes, path)
		}
	}
	return true
}

func (r *rpcTargets) fileChanges(params map[string]any) bool {
	if value, exists := params["fileChanges"]; exists {
		changes, ok := value.(map[string]any)
		if !ok {
			return false
		}
		for _, key := range slices.Sorted(maps.Keys(changes)) {
			if !r.fileChange(key, changes[key]) {
				return false
			}
		}
	}
	if value, exists := params["changes"]; exists {
		changes, ok := rpcList(value)
		if !ok {
			return false
		}
		for _, change := range changes {
			obj, _ := change.(map[string]any)
			if !r.fileChange(obj["path"], obj) {
				return false
			}
		}
	}
	return true
}

func (r *rpcTargets) permissionPaths(permissions map[string]any) bool {
	for key := range permissions {
		if key != "fileSystem" && key != "network" {
			return false
		}
	}
	if permissions["fileSystem"] == nil {
		return true
	}
	files, ok := permissions["fileSystem"].(map[string]any)
	if !ok {
		return false
	}
	for key := range files {
		if key != "read" && key != "write" && key != "entries" {
			return false
		}
	}
	for _, key := range []string{"read", "write", "entries"} {
		if files[key] == nil {
			continue
		}
		values, ok := rpcList(files[key])
		if !ok {
			return false
		}
		for _, value := range values {
			if key != "entries" {
				if !r.grant(value, key == "write") {
					return false
				}
				continue
			}
			entry, _ := value.(map[string]any)
			spec, _ := entry["path"].(map[string]any)
			access, _ := entry["access"].(string)
			if spec["type"] != nil && spec["type"] != "path" || access != "read" && access != "write" || !r.grant(spec["path"], access == "write") {
				return false
			}
		}
	}
	return true
}

func (r *rpcTargets) commandActions(value any) bool {
	if value == nil {
		return true
	}
	actions, ok := rpcList(value)
	if !ok {
		return false
	}
	for _, action := range actions {
		entry, ok := action.(map[string]any)
		if !ok || entry["path"] != nil && !r.grant(entry["path"], false) {
			return false
		}
	}
	return true
}

func rpcPolicy(req guard.RPCApprovalRequest) (guard.TurnSandboxPolicy, bool) {
	if req.SandboxPolicy != nil {
		p := *req.SandboxPolicy
		return p, !p.AllowGitWrite || p.GitDirAccess == "write"
	}
	p, err := ResolveTurnSandbox(guard.TurnSandboxRequest{Role: req.Role, Sandbox: req.Sandbox, CWD: req.CWD, Repo: req.Repo, ConfigDir: &req.ConfigDir, TurnTmp: &req.TurnTmp})
	return p, err == nil
}

func rpcDeniedPath(paths ProtectedPaths, cwd string, access rpcAccess, file bool) *guard.RPCApprovalDecision {
	path, err := Absolute(access.path, cwd, paths.Home)
	if err != nil {
		bad := rpcInvalid()
		return &bad
	}
	denied, err := paths.Touches(path, TouchOptions{IncludeAncestors: true, Write: &access.write})
	if err != nil {
		bad := rpcInvalid()
		return &bad
	}
	if denied {
		bad := rpcOutsideDecision()
		return &bad
	}
	if file {
		_, base := filepath.Split(path)
		info, err := os.Stat(path)
		if base == "" || base == "." || base == ".." || err == nil && info.IsDir() {
			bad := rpcInvalid()
			return &bad
		}
	}
	return nil
}

func rpcShell(params map[string]any, cwd string, paths ProtectedPaths, policy guard.TurnSandboxPolicy) *guard.RPCApprovalDecision {
	command, ok := rpcCommand(params["command"])
	segments := SplitCommands(command, paths.Home)
	if !ok || strings.ContainsRune(command, 0) || !slices.ContainsFunc(segments, func(s ShellCommand) bool { return len(s.Words) > 0 }) {
		bad := rpcInvalid()
		return &bad
	}
	mode := params["sandboxPermissions"]
	if mode != nil && mode != "use_default" || rpcPresent(params["proposedExecpolicyAmendment"]) || rpcPresent(params["requireEscalated"]) {
		return &guard.RPCApprovalDecision{Reason: "Cannot expand turn permissions.", Rule: rpcEscalation}
	}
	return rpcShellDecision(InspectShell(segments, cwd, paths, ShellOptions{RPCPolicy: &policy}))
}

func rpcShellDecision(check ShellCheck, err error) *guard.RPCApprovalDecision {
	if err != nil {
		bad := rpcInvalid()
		return &bad
	}
	if check.Denied != "" {
		rule := check.Rule
		if rule == "" {
			rule = rpcEscalation
		}
		return &guard.RPCApprovalDecision{Reason: check.Denied, Rule: rule}
	}
	return nil
}

// EvaluateRPCApproval evaluates the frozen turn and concrete requested paths.
// Malformed payloads never produce a partial grant.
func EvaluateRPCApproval(req guard.RPCApprovalRequest) guard.RPCApprovalDecision {
	if req.Role == "worker" || req.SandboxPolicy != nil && req.SandboxPolicy.Role == "worker" {
		return guard.RPCApprovalDecision{Reason: "Worker tools are disabled.", Rule: "guard:rpc.worker_tools_denied"}
	}
	if !guard.IsRPCApprovalMethod(req.Method) {
		return guard.RPCApprovalDecision{Reason: "Unsupported RPC approval method.", Rule: "guard:rpc.invalid_request"}
	}
	params := req.Params
	if params["networkApprovalContext"] != nil || rpcPresent(params["proposedNetworkPolicyAmendments"]) {
		return rpcNetwork()
	}
	var targets rpcTargets
	for _, key := range []string{"permissions", "additionalPermissions"} {
		if params[key] == nil {
			continue
		}
		permissions, ok := params[key].(map[string]any)
		if !ok {
			return rpcInvalid()
		}
		if permissions["network"] != nil {
			return rpcNetwork()
		}
		if !targets.permissionPaths(permissions) {
			return rpcInvalid()
		}
	}
	if req.Method == guard.RPCPermissionsApproval && params["permissions"] == nil || !targets.fileChanges(params) {
		return rpcInvalid()
	}
	if req.Method == guard.RPCFileChangeApproval && len(targets.changes) == 0 {
		return guard.RPCApprovalDecision{Reason: "File changes require concrete targets.", Rule: "guard:rpc.pathless_file_change"}
	}
	if !targets.commandActions(params["commandActions"]) {
		return rpcInvalid()
	}
	policy, ok := rpcPolicy(req)
	if !ok {
		return rpcInvalid()
	}
	home := runtimeenv.ResolveHostHome(nil)
	paths, err := ProtectedPathsForTurn(home, policy)
	if err != nil {
		return rpcInvalid()
	}
	cwd := policy.CWD
	if raw := params["cwd"]; raw != nil {
		value, ok := raw.(string)
		if !ok || strings.TrimSpace(value) == "" {
			return rpcInvalid()
		}
		cwd, err = Absolute(value, cwd, home)
		if err != nil {
			return rpcInvalid()
		}
	}
	blocked, err := paths.Touches(cwd, TouchOptions{})
	if err == nil && !blocked {
		var inside bool
		inside, err = Contained(cwd, policy.CWD, false)
		blocked = !inside
	}
	if err != nil {
		return rpcInvalid()
	}
	if blocked {
		return rpcOutsideDecision()
	}
	if params["grantRoot"] != nil && !targets.grant(params["grantRoot"], true) {
		return rpcInvalid()
	}
	for _, path := range targets.changes {
		if denial := rpcDeniedPath(paths, cwd, rpcAccess{path, true}, true); denial != nil {
			return *denial
		}
	}
	for _, access := range targets.grants {
		if denial := rpcDeniedPath(paths, cwd, access, false); denial != nil {
			return *denial
		}
	}
	if req.Method == guard.RPCCommandApproval {
		if denial := rpcShell(params, cwd, paths, policy); denial != nil {
			return *denial
		}
	}
	return guard.RPCApprovalDecision{Accept: true, Rule: policy.PolicyID}
}
