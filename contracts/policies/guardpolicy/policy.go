package guardpolicy

import (
	"fmt"
	"maps"
	"os"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/schema"
)

// Default returns a fresh snapshot so callers cannot change another role's policy.
func Default() GuardPolicy        { return mustParse(DefaultJSON) }
func GetGuardPolicy() GuardPolicy { return Default() }

func mustParse(data string) GuardPolicy {
	p, err := Parse([]byte(data))
	if err != nil {
		panic(err)
	}
	return p
}

func LoadGuardPolicy(path string) (GuardPolicy, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return GuardPolicy{}, fmt.Errorf("Failed to load guard policy %s: %w", path, err)
	}
	return parse(data, path)
}

func Parse(data []byte) (GuardPolicy, error) { return parse(data, "guard-policy.json") }

func parse(data []byte, path string) (GuardPolicy, error) {
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		return GuardPolicy{}, fmt.Errorf("Failed to load guard policy %s: %w", path, err)
	}
	root, err := schema.CheckKeys(raw, []string{"schema_version", "limits", "paths", "host_confirmation", "host_roles", "sandboxes", "rpc_roles"}, "guard policy root")
	if err != nil {
		return GuardPolicy{}, err
	}
	if root["schema_version"] != GuardPolicyVersion {
		return GuardPolicy{}, fmt.Errorf("Unsupported guard policy schema_version")
	}
	p := GuardPolicy{SchemaVersion: GuardPolicyVersion}
	p.Limits, err = parseLimits(root["limits"])
	if err != nil {
		return GuardPolicy{}, err
	}
	p.Paths, err = parsePaths(root["paths"])
	if err != nil {
		return GuardPolicy{}, err
	}
	p.HostConfirmation, err = parseConfirmation(root["host_confirmation"])
	if err != nil {
		return GuardPolicy{}, err
	}
	p.HostRoles, err = parseHostRoles(root["host_roles"])
	if err != nil {
		return GuardPolicy{}, err
	}
	p.Sandboxes, err = parseSandboxes(root["sandboxes"])
	if err != nil {
		return GuardPolicy{}, err
	}
	p.RPCRoles, err = parseRPCRoles(root["rpc_roles"], p.Sandboxes)
	if err != nil {
		return GuardPolicy{}, err
	}
	return p, nil
}

func parseLimits(raw any) (GuardLimits, error) {
	keys := []string{"max_blob_bytes", "nested_shell_max_depth"}
	obj, err := schema.CheckKeys(raw, keys, "guard policy limits")
	if err != nil {
		return GuardLimits{}, err
	}
	for _, key := range keys {
		v, ok := obj[key].(int)
		if !ok || v < 1 {
			return GuardLimits{}, fmt.Errorf("Invalid guard policy limits.%s: expected positive integer", key)
		}
	}
	return GuardLimits{obj["max_blob_bytes"].(int), obj["nested_shell_max_depth"].(int)}, nil
}

func deniedSubpaths(raw any) ([][]string, error) {
	const field = "guard policy paths.non_coordinator_denied_subpaths"
	rows, ok := raw.([]any)
	if !ok || len(rows) == 0 {
		return nil, fmt.Errorf("Invalid %s: expected non-empty list", field)
	}
	var paths [][]string
	for _, row := range rows {
		parts, ok := row.([]any)
		if !ok || len(parts) == 0 {
			return nil, fmt.Errorf("Invalid %s: expected non-empty path", field)
		}
		path := make([]string, len(parts))
		for i, part := range parts {
			v, err := schema.NonEmptyStr(part, field)
			if err != nil {
				return nil, err
			}
			segment := pathrules.Fold(v)
			if segment == "." || segment == ".." || strings.ContainsAny(segment, "/\\") {
				return nil, fmt.Errorf("Invalid %s: expected path segments", field)
			}
			path[i] = segment
		}
		paths = append(paths, path)
	}
	return paths, nil
}

func stringLists(obj map[string]any, field string, keys []string) (map[string][]string, error) {
	result := make(map[string][]string)
	for _, key := range keys {
		list, err := schema.StrTuple(obj[key], field+"."+key)
		if err != nil {
			return nil, err
		}
		result[key] = list
	}
	return result, nil
}

func parsePaths(raw any) (GuardPathsPolicy, error) {
	const field = "guard policy paths"
	credentials := []string{"credential_roots", "credential_filenames", "codex_sensitive_paths", "codex_home_sensitive_entries"}
	workers := []string{"worker_readonly_roots", "worker_denied_roots"}
	keys := slices.Concat(credentials, workers)
	obj, err := schema.CheckKeys(raw, append(keys, "runs_root", "non_coordinator_denied_subpaths"), field)
	if err != nil {
		return GuardPathsPolicy{}, err
	}
	lists, err := stringLists(obj, field, credentials)
	if err != nil {
		return GuardPathsPolicy{}, err
	}
	runs, err := schema.NonEmptyStr(obj["runs_root"], field+".runs_root")
	if err != nil {
		return GuardPathsPolicy{}, err
	}
	worker, err := stringLists(obj, field, workers)
	if err != nil {
		return GuardPathsPolicy{}, err
	}
	subpaths, err := deniedSubpaths(obj["non_coordinator_denied_subpaths"])
	if err != nil {
		return GuardPathsPolicy{}, err
	}
	return GuardPathsPolicy{
		CredentialRoots: lists["credential_roots"], CredentialFilenames: lists["credential_filenames"],
		CodexSensitivePaths: lists["codex_sensitive_paths"], CodexHomeSensitiveEntries: lists["codex_home_sensitive_entries"],
		RunsRoot: runs, WorkerReadonlyRoots: worker["worker_readonly_roots"], WorkerDeniedRoots: worker["worker_denied_roots"],
		NonCoordinatorDeniedSubpaths: subpaths,
	}, nil
}

func parseConfirmation(raw any) (HostConfirmationPolicy, error) {
	const field = "guard policy host_confirmation"
	const flagsField = field + ".force_ask_bbx_flags"
	keys := []string{"ask_bbx", "force_ask_bbx", "release_scripts", "host_programs", "git_force_ask_subcommands", "release_rule_files"}
	obj, err := schema.CheckKeys(raw, append(keys, "force_ask_bbx_flags"), field)
	if err != nil {
		return HostConfirmationPolicy{}, err
	}
	commands, ok := obj["force_ask_bbx_flags"].(map[string]any)
	if !ok || len(commands) == 0 {
		return HostConfirmationPolicy{}, fmt.Errorf("Invalid %s: expected non-empty object", flagsField)
	}
	names := slices.Sorted(maps.Keys(commands))
	for _, name := range names {
		if _, err := schema.NonEmptyStr(name, flagsField); err != nil {
			return HostConfirmationPolicy{}, err
		}
	}
	flags, err := stringLists(commands, flagsField, names)
	if err != nil {
		return HostConfirmationPolicy{}, err
	}
	lists, err := stringLists(obj, field, keys)
	if err != nil {
		return HostConfirmationPolicy{}, err
	}
	return HostConfirmationPolicy{
		AskBBX: lists["ask_bbx"], ForceAskBBX: lists["force_ask_bbx"], ForceAskBBXFlags: flags,
		ReleaseScripts: lists["release_scripts"], HostPrograms: lists["host_programs"],
		GitForceAskSubcommands: lists["git_force_ask_subcommands"], ReleaseRuleFiles: lists["release_rule_files"],
	}, nil
}

func parseHostRoles(raw any) (HostRolesPolicy, error) {
	const field = "guard policy host_roles"
	keys := []string{"squad_lead_bbx", "deputy_bbx", "coordinator_extra_bbx", "codex_subagent_bbx", "host_subagent_bbx"}
	obj, err := schema.CheckKeys(raw, keys, field)
	if err != nil {
		return HostRolesPolicy{}, err
	}
	lists, err := stringLists(obj, field, keys)
	if err != nil {
		return HostRolesPolicy{}, err
	}
	return HostRolesPolicy{
		SquadLeadBBX: lists["squad_lead_bbx"], DeputyBBX: lists["deputy_bbx"],
		CoordinatorExtraBBX: lists["coordinator_extra_bbx"], CodexSubagentBBX: lists["codex_subagent_bbx"],
		HostSubagentBBX: lists["host_subagent_bbx"],
	}, nil
}
