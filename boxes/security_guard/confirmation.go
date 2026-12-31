package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
)

const (
	roleDenied       = "guard:host.bbx_role_denied"
	deputyRoleDenied = "guard:deputy.bbx_role_denied"
	confirmCommand   = "guard:host.confirm_command"
	invalidRequest   = "guard:host.invalid_request"
	protectedPath    = "guard:host.protected_path"
	branchProtect    = "guard:host.branch_protect"
)

func hostDenial(reason, rule string) guard.GuardVerdict {
	if reason == SliceWorktreeWriteDeny {
		rule = "guard:host.slice_write"
	}
	if rule == "" {
		rule = protectedPath
	}
	return guard.GuardVerdict{Action: guard.VerdictDeny, Reason: reason, Rule: rule}
}

func confirmationMessage(prefix string, reasons []string) string {
	if len(reasons) == 0 {
		return prefix + "."
	}
	return prefix + " (" + strings.Join(reasons, ", ") + ")."
}

// ForceAskFlag uses flag presence for both host arguments and literal CLI words.
func ForceAskFlag(command string, args any) string {
	for _, flag := range guardpolicy.GetGuardPolicy().HostConfirmation.ForceAskBBXFlags[command] {
		switch values := args.(type) {
		case map[string]any:
			key := strings.ReplaceAll(strings.TrimPrefix(flag, "--"), "-", "_")
			if _, found := values[key]; found {
				return flag
			}
		case []string:
			for _, word := range values {
				if name, _, _ := strings.Cut(word, "="); name == flag {
					return flag
				}
			}
		}
	}
	return ""
}

func deputyBBXAllowed(command string, args map[string]any, lock *guard.SubagentLock) bool {
	if !slices.Contains(guardpolicy.GetGuardPolicy().HostRoles.DeputyBBX, command) {
		return false
	}
	switch command {
	case "exec":
		mode, ok := args["sandbox"]
		return !ok || mode == "readonly"
	case "delegate":
		return (args["action"] == "shrink" || args["action"] == "escalate") && args["branch"] == lock.Branch
	}
	return true
}

// Role checks only narrow permissions. Payload, binding, path and scope checks
// are still required even when this returns nil.
func bbxRoleDenial(command string, args map[string]any, identity guard.SessionIdentity) *guard.GuardVerdict {
	roles := guardpolicy.GetGuardPolicy().HostRoles
	lock := identity.Lock
	denied := hostDenial("Host subagent cannot execute this BBX command.", roleDenied)
	if identity.Kind == guard.AuthSubagent {
		if !slices.Contains(roles.HostSubagentBBX, command) {
			return &denied
		}
		return nil
	}
	deputy := lock != nil && lock.Role == guard.RoleDeputy
	if command == "consult" {
		denied.Reason = "Only an unlocked host subagent may consult."
		if deputy {
			denied.Rule = deputyRoleDenied
		}
		return &denied
	}
	if lock != nil {
		force := slices.Contains(guardpolicy.GetGuardPolicy().HostConfirmation.ForceAskBBX, command) || ForceAskFlag(command, args) != ""
		if deputy {
			if force || !deputyBBXAllowed(command, args, lock) {
				denied = hostDenial("Deputy cannot execute this BBX operation.", deputyRoleDenied)
				return &denied
			}
		} else if force || !slices.Contains(roles.SquadLeadBBX, command) {
			denied.Reason = "The branch lock cannot execute this BBX command."
			return &denied
		}
	}
	return nil
}

// A Codex merge-main prompts at the OCC boundary after revalidating the head.
func bbxConfirmation(command string, args map[string]any, codex bool) *guard.GuardVerdict {
	policy := guardpolicy.GetGuardPolicy().HostConfirmation
	flag := ForceAskFlag(command, args)
	action := guard.VerdictAsk
	if flag != "" || slices.Contains(policy.ForceAskBBX, command) && (!codex || command != "merge-main") {
		action = guard.VerdictForceAsk
	} else if !slices.Contains(policy.AskBBX, command) {
		return nil
	}
	label := strings.TrimSpace("bbx " + command + " " + flag)
	if !codex {
		label = confirmationMessage("BBX operation requires host confirmation", []string{label})
	}
	return &guard.GuardVerdict{Action: action, Rule: confirmCommand, Reason: label}
}
