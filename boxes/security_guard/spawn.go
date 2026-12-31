package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
)

func validDeputyLaunch(args map[string]any, lock guard.SubagentLock, binding guard.BranchBindingLookup) bool {
	specs := []any{args}
	if raw, found := args["Subagents"]; found {
		_, hasType := args["TypeName"]
		_, hasPrompt := args["Prompt"]
		specs, _ = raw.([]any)
		if len(specs) == 0 || hasType || hasPrompt {
			return false
		}
	}
	for _, item := range specs {
		spec, ok := item.(map[string]any)
		if !ok || spec["TypeName"] != lead.DeputyAgent {
			return false
		}
		prompt, _ := spec["Prompt"].(string)
		if !strings.HasPrefix(prompt, lockStart) {
			return false
		}
		deputy := parseLockIdentity(firstLine(prompt)).Lock
		if deputy == nil || deputy.Role != guard.RoleDeputy || deputy.ParentBranch != lock.Branch || !samePathForms(deputy.Repo, lock.Repo) {
			return false
		}
		status, err := deputyStatus(binding, *deputy)
		if err != nil {
			return false
		}
		protection, err := effectiveProtect(*deputy, status)
		if err != nil {
			return false
		}
		for _, pattern := range lock.Protect {
			if !slices.Contains(protection, pattern) {
				return false
			}
		}
	}
	return true
}

// lockedSpawn is limited to one level of delegation. Manage operations do
// not create a new binding and cannot grant a deputy the right to delegate.
func lockedSpawn(req guard.HostToolRequest, lock guard.SubagentLock, binding guard.BranchBindingLookup) guard.GuardVerdict {
	if lock.Role == guard.RoleDeputy {
		return hostDenial("Deputies cannot manage subagents.", "guard:deputy.spawn_denied")
	}
	tool := strings.ToLower(req.ToolName)
	if tool == "invoke_subagent" && validDeputyLaunch(req.Args, lock, binding) ||
		tool == "manage_subagents" && (req.Args["Action"] == "list" || req.Args["Action"] == "kill") {
		return guard.GuardVerdict{Action: guard.VerdictAllow}
	}
	return hostDenial("Invalid squad subagent operation.", spawnDenied)
}
