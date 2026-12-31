// Package settings binds thread permissions to the frozen turn policy.
package settings

import (
	"maps"
	"path/filepath"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

const DefaultNeutralWorkerInstructions = "Follow the task instructions and report the outcome accurately."

type SandboxMismatch string

func (e SandboxMismatch) Error() string { return string(e) }

type record = map[string]any

func ThreadParams(request record, policy guard.TurnSandboxPolicy, tier *string) record {
	multi, _ := request["multi_agent"].(bool)
	features := record{"multi_agent": multi, "multi_agent_v2": multi}
	if policy.Role == "worker" {
		features = record{"shell_tool": false, "unified_exec": false, "unified_exec_tty": false,
			"shell_snapshot": false, "multi_agent": false, "multi_agent_v2": false}
	}
	config := record{
		"features":            features,
		"default_permissions": policy.ProfileName,
		"permissions": record{policy.ProfileName: record{
			"filesystem": maps.Clone(policy.Filesystem), "network": record{"enabled": policy.NetworkAccess},
		}},
		"shell_environment_policy": record{"inherit": "core", "set": maps.Clone(policy.EnvSet)},
	}
	if effort, _ := request["effort"].(string); effort != "" {
		config["model_reasoning_effort"] = effort
	}
	instructions, _ := request["instructions"].(string)
	if instructions == "" {
		instructions = DefaultNeutralWorkerInstructions
	}
	params := record{"cwd": policy.CWD, "approvalPolicy": "on-request", "approvalsReviewer": "user", "developerInstructions": instructions, "config": config}
	if policy.Sandbox == "readonly" {
		config["project_doc_max_bytes"] = 0
	}
	if model, _ := request["model"].(string); model != "" {
		params["model"] = model
	}
	if tier != nil && *tier != "" {
		params["serviceTier"] = *tier
	}
	return params
}

func checkSandbox(raw any, policy guard.TurnSandboxPolicy) error {
	sandbox, _ := raw.(record)
	if sandbox["networkAccess"] != false {
		return SandboxMismatch("Codex did not confirm disabled network access")
	}
	value, provided := sandbox["writableRoots"]
	roots, list := value.([]any)
	if policy.Sandbox == "readonly" {
		if sandbox["type"] != "readOnly" || provided && (!list || len(roots) > 0) {
			return SandboxMismatch("Codex did not confirm a read-only sandbox")
		}
		return nil
	}
	if sandbox["type"] != "workspaceWrite" || sandbox["excludeSlashTmp"] != true || sandbox["excludeTmpdirEnvVar"] != true ||
		(provided && !list) || policy.TurnTmp == nil || *policy.TurnTmp == "" {
		return SandboxMismatch("Invalid Codex workspace sandbox")
	}
	actual := map[string]bool{}
	for _, root := range roots {
		path, _ := root.(string)
		if !filepath.IsAbs(path) {
			return SandboxMismatch("Invalid Codex workspace sandbox")
		}
		actual[runtimeenv.ResolveCanonicalPath(path)] = true
	}
	if !matchesWritable(actual, policy) {
		return SandboxMismatch("Codex workspace sandbox does not match the frozen writable roots")
	}
	return nil
}

func matchesWritable(actual map[string]bool, policy guard.TurnSandboxPolicy) bool {
	if !actual[runtimeenv.ResolveCanonicalPath(*policy.TurnTmp)] {
		return false
	}
	allowed := map[string]bool{}
	for path, mode := range policy.Filesystem {
		if mode == "write" {
			allowed[runtimeenv.ResolveCanonicalPath(path)] = true
		}
	}
	for path := range actual {
		if !allowed[path] {
			return false
		}
	}
	return true
}

func CheckSecurity(settings record, policy guard.TurnSandboxPolicy, opening bool) error {
	for _, pair := range [][2]string{{"approvalPolicy", "on-request"}, {"approvalsReviewer", "user"}} {
		if value, present := settings[pair[0]]; (opening || present) && value != pair[1] {
			return SandboxMismatch("Codex did not confirm " + pair[0] + "=" + pair[1])
		}
	}
	if value, present := settings["activePermissionProfile"]; opening || present {
		if profile, ok := value.(record); ok && profile["extends"] == nil {
			value = profile["id"]
		}
		if value != policy.ProfileName {
			return SandboxMismatch("Codex activePermissionProfile does not match the frozen turn profile")
		}
	}
	if value, present := settings["cwd"]; present {
		cwd, _ := value.(string)
		if !filepath.IsAbs(cwd) || runtimeenv.ResolveCanonicalPath(cwd) != runtimeenv.ResolveCanonicalPath(policy.CWD) {
			return SandboxMismatch("Codex thread does not match the requested working directory")
		}
	}
	if sandbox, present := settings["sandbox"]; opening || present {
		if err := checkSandbox(sandbox, policy); err != nil {
			return err
		}
	}
	if sandbox, present := settings["sandboxPolicy"]; present {
		return checkSandbox(sandbox, policy)
	}
	return nil
}
