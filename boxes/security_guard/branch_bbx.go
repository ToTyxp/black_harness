package securityguard

import (
	"errors"
	"fmt"
	"strings"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func reservedBranch(command string, args map[string]any, deputy bool) bool {
	branch, _ := args["branch"].(string)
	base, _ := args["base"].(string)
	if command == "branch" && !vocab.IsOrdinaryBranch(base) {
		return true
	}
	if command == "delegate" && args["action"] == "open" {
		id, _ := args["deputy_id"].(string)
		return !vocab.IsOrdinaryBranch(branch) || !vocab.IsOrdinaryBranch(id)
	}
	if vocab.IsOrdinaryBranch(branch) {
		return false
	}
	if command == "delegate" || command == "merge-branch" || deputy && inSet(leaseCommands, command) {
		parent, child, found := strings.Cut(branch, vocab.DelegationBranchSep)
		return !found || parent == "" || child == "" || !vocab.IsOrdinaryBranch(parent) || !vocab.IsOrdinaryBranch(child)
	}
	return true
}

func shrinkScope(raw any, status guard.BranchWorktreeStatus) (bool, error) {
	patterns, err := patternStrings(raw)
	if err != nil {
		return false, err
	}
	inner, err := pathrules.CompileScope(patterns, true)
	if err != nil {
		return false, err
	}
	outer, err := pathrules.CompileScope(status.AllowedScope, true)
	if err != nil {
		return false, err
	}
	return pathrules.StrictShrink(inner, outer)
}

func leaseTarget(command string, args map[string]any, lock guard.SubagentLock, status guard.BranchWorktreeStatus) (string, error) {
	branch, ok := args["branch"].(string)
	if !ok {
		return "", errors.New("missing branch")
	}
	if !strings.Contains(branch, "/") && branch != "HEAD" && !strings.EqualFold(branch, vocab.ShortBranchName(vocab.MainRef)) {
		branch = "feat/" + branch
	}
	ref, err := vocab.ParseBranchRef(branch, true, "vocab")
	if err != nil {
		return "", err
	}
	if vocab.ShortBranchName(ref) != lock.Branch {
		return fmt.Sprintf("BBX %s targets a different branch.", command), nil
	}
	if (command == "submit" || command == "review") && lock.Role == guard.RoleSquadLead {
		if _, kept, err := retainedProtection(args, lock, status); err != nil || !kept {
			return fmt.Sprintf("BBX %s must retain all protected branch globs.", command), err
		}
	}
	return "", nil
}

func checkBranchBBX(command string, args map[string]any, cwd string, paths ProtectedPaths, lock guard.SubagentLock, binding guard.BranchBindingLookup, req guard.HostToolRequest, status guard.BranchWorktreeStatus) (string, error) {
	if args["slices"] == "-" || args["patch"] == "-" {
		return "BBX payload must be available for branch policy inspection.", nil
	}
	if repo := args["repo"]; repo != nil {
		raw, ok := repo.(string)
		if !ok {
			return "", errors.New("invalid repository path")
		}
		path, err := Absolute(raw, cwd, paths.Home)
		if err != nil || !samePathForms(path, lock.Repo) && !(command == "exec" && status.Registered && samePathForms(path, status.ChildWT)) {
			return "BBX repository argument differs from the branch lock.", err
		}
	}
	if command == "delegate" && lock.Role == guard.RoleDeputy && args["action"] == "shrink" {
		if smaller, err := shrinkScope(args["allow"], status); err != nil || !smaller {
			return "Delegation shrink must narrow the active write scope.", err
		}
	}
	if inSet(leaseCommands, command) || command == "review" {
		if reason, err := leaseTarget(command, args, lock, status); err != nil || reason != "" {
			return reason, err
		}
	}
	if _, hasOut := args["out"]; hasOut && (command == "exec" || command == "review") {
		for _, operand := range mcp.HostPathAccess(command, args) {
			if operand.Write {
				if reason, err := execOutDenial(operand.Path, lock, status, req, cwd, paths, command == "exec"); err != nil || reason != "" {
					return reason, err
				}
			}
		}
		return "", nil
	}
	if inSet(branchRunCommands, command) || command == "status" && args["run_id"] != nil && args["run_id"] != "" {
		return runBindingDenial(command, args, lock, status, binding), nil
	}
	return "", nil
}

func leadDelegationAllowed(command string, args map[string]any, lock guard.SubagentLock, status guard.BranchWorktreeStatus, binding guard.BranchBindingLookup) bool {
	if binding == nil || !status.Registered || status.DelegationID != "" {
		return false
	}
	action := "merge-branch"
	if command == "delegate" {
		action, _ = args["action"].(string)
	}
	branch, _ := args["branch"].(string)
	parent, err := vocab.ParseBranchRef(lock.Branch, true, "vocab")
	if err != nil {
		return false
	}
	if action == "open" {
		if _, ok, err := retainedProtection(args, lock, status); err != nil || !ok || branch != lock.Branch {
			return false
		}
		current, err := binding.ActiveBranch(lock.Repo, lock.Branch)
		return err == nil && current.TargetRef == parent && current.Contract.DelegationDepth == 0
	}
	if action != "takeover" && action != "abort" && action != "merge-branch" {
		return false
	}
	if !strings.Contains(branch, "/") {
		branch = "feat/" + branch
	}
	ref, err := vocab.ParseBranchRef(branch, true, "vocab")
	short := vocab.ShortBranchName(ref)
	if err != nil || !strings.HasPrefix(short, lock.Branch+vocab.DelegationBranchSep) {
		return false
	}
	child, err := branchStatus(binding, lock.Repo, short)
	state := "ACTIVE"
	if action == "takeover" {
		state = "ESCALATED"
	}
	return err == nil && child.Registered && child.DelegationID != "" && child.DelegationParentRef == string(parent) && child.DelegationState == state
}
