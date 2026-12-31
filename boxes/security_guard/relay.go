package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
)

// RelayDecision returns nil only for non-relay traffic. Matching the frozen
// dispatch permits the existing host checks to continue and never grants access.
func RelayDecision(req guard.HostToolRequest, identity guard.SessionIdentity, binding guard.BranchBindingLookup) *guard.GuardVerdict {
	entry := strings.TrimLeftFunc(req.LastUserInput, hostSpace)
	if !strings.HasPrefix(entry, "{") {
		return nil
	}
	raw, err := jsonstrict.Decode([]byte(entry))
	payload, _ := raw.(map[string]any)
	_, relay := payload["bbx_relay"]
	if !relay && (err == nil || !strings.Contains(entry, `"bbx_relay"`)) {
		return nil
	}
	denied := &guard.GuardVerdict{Action: guard.VerdictDeny, Identity: &identity, Rule: "guard:host.relay_denied", Reason: "Relay may only contact its registered squad lead."}
	if err != nil {
		denied.Reason = "Invalid relay JSON."
		return denied
	}
	if identity.Kind != guard.AuthCoordinator || binding == nil {
		return denied
	}
	prompt, _ := payload["lock"].(string)
	lock := Authenticate(guard.HostToolRequest{ToolName: "invoke_subagent", LastUserInput: prompt}).Lock
	cwd := req.CWD
	if cwd == "" {
		cwd = req.Workspace
	}
	if lock == nil || lock.Role != guard.RoleSquadLead || runtimeenv.ResolvePath(lock.Repo) != runtimeenv.ResolvePath(cwd) {
		return denied
	}
	status, err := binding.ResolveChildWorktree(lock.Repo, lock.Branch)
	if err != nil || status == nil || !status.Registered || status.DelegationID != "" {
		return denied
	}
	protect, err := NormalizeProtectedGlobs(status.Protect)
	if err != nil || !slices.Equal(protect, lock.Protect) {
		return denied
	}
	action, _ := payload["bbx_relay"].(string)
	tier, _ := payload["tier"].(string)
	recipient, _ := payload["recipient"].(string)
	if action == "start" && req.ToolName == "invoke_subagent" && matchingSquad(req.Args, tier, prompt) ||
		req.ToolName == "send_message" && matchingResume(req.Args, action, recipient) {
		return &guard.GuardVerdict{Action: guard.VerdictAbstain, Identity: &identity}
	}
	return denied
}

func matchingSquad(args map[string]any, tier, prompt string) bool {
	spec := args
	if group, found := args["Subagents"]; found {
		items, ok := group.([]any)
		if !ok || len(items) != 1 {
			return false
		}
		spec, _ = items[0].(map[string]any)
	}
	model, explicit := spec["Model"]
	if !explicit {
		model = "inherit"
	}
	return spec["TypeName"] == lead.SquadAgent && spec["Prompt"] == prompt &&
		slices.Contains(lead.LeadTiers(), tier) && model == tier &&
		(spec["Workspace"] == nil || spec["Workspace"] == "")
}

func matchingResume(args map[string]any, action, recipient string) bool {
	message, ok := lead.RelayResume()[action]
	return ok && recipient != "" && args["Recipient"] == recipient && args["Message"] == message
}
