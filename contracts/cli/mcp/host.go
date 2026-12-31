// Package mcp describes the BBX tools and translates host arguments to the
// public CLI wire format. It never opens a path or runs the supplied command.
package mcp

import (
	"fmt"
	"maps"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

const (
	ServerKey  = "bbx"
	ToolPrefix = "bbx_"
)

func CoreSubcommands() []string {
	return []string{"branch", "delegate", "submit", "wait", "abort", "review", "exec", "consult", "merge-main", "merge-branch", "status"}
}

func RecoverySubcommands() []string {
	return []string{"run", "land-batch", "update-spec", "reverify"}
}

func ExposedSubcommands() []string {
	return slices.Concat(CoreSubcommands(), RecoverySubcommands())
}

func ToolName(command string) string {
	return ToolPrefix + strings.ReplaceAll(command, "-", "_")
}

func Subcommand(tool string) (string, bool) {
	raw, ok := strings.CutPrefix(tool, ToolPrefix)
	command := strings.ReplaceAll(raw, "_", "-")
	if !ok || !slices.Contains(ExposedSubcommands(), command) {
		return "", false
	}
	return command, true
}

func PluginServerNames() []string {
	return []string{ServerKey, "bbx-runtime_bbx"}
}

func isServer(raw any) bool {
	name, ok := raw.(string)
	return ok && (slices.Contains(PluginServerNames(), name) || strings.HasSuffix(name, "_"+ServerKey))
}

func hostValue(args map[string]any, name string, fallback any) any {
	if v, ok := args[name]; ok {
		return v
	}
	camel := strings.ToLower(name[:1]) + name[1:]
	if v, ok := args[camel]; ok {
		return v
	}
	return fallback
}

func stripMeta(args map[string]any) (map[string]any, error) {
	value, ok := args["toolSummary"]
	if !ok {
		return args, nil
	}
	if _, ok := value.(string); !ok {
		return nil, fmt.Errorf("toolSummary requires a string")
	}
	clean := maps.Clone(args)
	delete(clean, "toolSummary")
	return clean, nil
}

func hostCall(tool string, args map[string]any) (string, any) {
	if tool == "call_mcp_tool" {
		server := hostValue(args, "ServerName", nil)
		name, _ := hostValue(args, "ToolName", nil).(string)
		if !isServer(server) {
			return "", nil
		}
		command, _ := Subcommand(name)
		return command, hostValue(args, "Arguments", map[string]any{})
	}
	if command, ok := Subcommand(tool); ok {
		return command, args
	}
	split := strings.LastIndex(tool, "_"+ToolPrefix)
	if split < 0 || !isServer(tool[:split]) {
		return "", nil
	}
	command, _ := Subcommand(tool[split+1:])
	return command, args
}

// NormalizeHostTool returns an empty command and no error for unrelated calls.
func NormalizeHostTool(tool string, args map[string]any) (string, map[string]any, error) {
	command, raw := hostCall(tool, args)
	if command == "" {
		return "", nil, nil
	}
	if encoded, ok := raw.(string); ok {
		value, err := jsonstrict.Load([]byte(encoded), "mcp")
		if err != nil {
			return "", nil, fmt.Errorf("BBX MCP arguments must be a valid JSON object (%s)", err.(*vocab.BbxError).Code)
		}
		raw = value
	}
	obj, ok := raw.(map[string]any)
	if !ok {
		return "", nil, fmt.Errorf("BBX MCP arguments must be a JSON object")
	}
	clean, err := stripMeta(obj)
	return command, clean, err
}

func requireHostPath(name string, value any) error {
	path, ok := value.(string)
	if !ok || strings.ContainsRune(path, 0) || !filepath.IsAbs(path) {
		return fmt.Errorf("%s requires an absolute host path", name)
	}
	return nil
}

// The host path is lexical. Removing ".." here could change the operand if a
// preceding component is a symlink.
func bindPath(workspace, suffix string) string {
	prefix := "/"
	if strings.HasPrefix(workspace, "//") && !strings.HasPrefix(workspace, "///") {
		prefix = "//"
	}
	var parts []string
	for item := range strings.SplitSeq(workspace+"/"+suffix, "/") {
		if item != "" && item != "." {
			parts = append(parts, item)
		}
	}
	return prefix + strings.Join(parts, "/")
}

// BindWorkspace substitutes only the repo default declared by the grammar.
func BindWorkspace(command string, args map[string]any, workspace string) (map[string]any, error) {
	spec, ok := grammar.Lookup(command)
	if !ok {
		return nil, fmt.Errorf("Unknown BBX MCP subcommand: %s", command)
	}
	def := spec.MCPRepoDefault
	if repo, present := args["repo"]; def == "" || present && repo != def {
		return args, nil
	}
	if err := requireHostPath("workspace", workspace); err != nil {
		return nil, err
	}
	bound := map[string]any{}
	maps.Copy(bound, args)
	bound["repo"] = bindPath(workspace, def)
	return bound, nil
}

type PathAccess struct {
	Path  string
	Write bool
}

// Guard extraction runs before argument validation. Inspect references even in
// a malformed nested spec so the guard sees every requested host path.
func references(command string, args map[string]any) []map[string]any {
	var refs []map[string]any
	switch command {
	case "submit":
		items, _ := args["slices"].([]any)
		for _, item := range items {
			slice, _ := item.(map[string]any)
			spec, _ := slice["spec"].(map[string]any)
			refs = append(refs, slice, spec)
		}
	case "update-spec":
		patch, _ := args["patch"].(map[string]any)
		refs = append(refs, patch)
	}
	return refs
}

func HostPathAccess(command string, args map[string]any) []PathAccess {
	spec, ok := grammar.Lookup(command)
	if !ok {
		return []PathAccess{}
	}
	var keys []string
	for _, p := range spec.Operands() {
		if p.Name == "repo" {
			keys = append(keys, p.Name)
		}
	}
	for _, opt := range spec.Options {
		if opt.FileOperand {
			keys = append(keys, optionKey(opt.Flag))
		}
	}
	paths := []PathAccess{}
	for _, key := range keys {
		value, exists := args[key]
		if key == "repo" && !exists && spec.MCPRepoDefault != "" {
			value = spec.MCPRepoDefault
		}
		if path, ok := value.(string); ok {
			paths = append(paths, PathAccess{path, key == "out"})
			if key == "out" && strings.TrimSpace(path) != "" {
				paths = append(paths, PathAccess{path + ".partial", true})
			}
		}
	}
	for _, ref := range references(command, args) {
		for _, key := range []string{"plan", "prior_review"} {
			if path, ok := ref[key].(string); ok {
				paths = append(paths, PathAccess{path, false})
			}
		}
	}
	return paths
}

func VerifyCommands(command string, args map[string]any) []string {
	result := []string{}
	switch command {
	case "submit", "update-spec":
		if cmd, ok := args["verify_cmd"].(string); command == "submit" && ok {
			result = append(result, cmd)
		}
		for _, ref := range references(command, args) {
			if cmd, ok := ref["verify_cmd"].(string); ok && (command == "update-spec" || strings.TrimSpace(cmd) != "") {
				result = append(result, cmd)
			}
		}
	case "branch", "delegate", "review":
		if gate, ok := args["gate"].(string); ok {
			result = append(result, gate)
		}
	}
	return result
}
