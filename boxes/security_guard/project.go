package securityguard

import (
	"errors"
	"path/filepath"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/vocab"
)

const codexInstance = "This operation requires a Codex branch instance."

func requiresProject(command string) bool {
	return inSet(leaseCommands, command) || command == "lead" || command == "merge-main" || command == "merge-branch" || command == "branch" || command == "delegate"
}

func projectRepo(args map[string]any, cwd, home string) (string, error) {
	name, ok := args["repo"].(string)
	if !ok {
		return "", errors.New("missing project repository")
	}
	path, err := Absolute(name, cwd, home)
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(path)
}

func projectDelegation(repo, branch string, args map[string]any, binding guard.BranchBindingLookup) (string, error) {
	if args["action"] != "open" {
		child, err := branchStatus(binding, repo, branch)
		if err != nil {
			return "", err
		}
		index := strings.LastIndex(branch, vocab.DelegationBranchSep)
		if index < 0 {
			return "", errors.New("missing delegation parent")
		}
		branch = branch[:index]
		ref, err := vocab.ParseBranchRef(branch, true, "vocab")
		if err != nil || !child.Registered || child.DelegationID == "" || child.DelegationParentRef != string(ref) {
			return "Cannot verify the delegation parent.", err
		}
	}
	snapshot, err := binding.ActiveBranch(repo, branch)
	if err != nil {
		return "", err
	}
	ref, err := vocab.ParseBranchRef(branch, true, "vocab")
	if err != nil || snapshot.Coordinator != "codex" || snapshot.TargetRef != ref || snapshot.Contract.DelegationDepth != 0 || snapshot.Contract.DelegationID != nil && *snapshot.Contract.DelegationID != "" {
		return codexInstance, err
	}
	return "", nil
}

// Registration names the coordinator. Subsequent delivery operations must
// refer to the active instance of this project, or to its own delegation.
func projectDenial(command string, args map[string]any, cwd, home, workspace string, binding guard.BranchBindingLookup) (string, error) {
	repo, err := projectRepo(args, cwd, home)
	if err != nil {
		return "", err
	}
	if repo != workspace {
		return "BBX target differs from the enabled Codex project.", nil
	}
	if command == "branch" {
		if args["coordinator"] != "codex" {
			return "Use --coordinator codex when registering the branch.", nil
		}
		return "", nil
	}
	branch, ok := args["branch"].(string)
	if !ok || binding == nil {
		return "", errors.New("missing branch binding")
	}
	if command == "delegate" {
		return projectDelegation(repo, branch, args, binding)
	}
	snapshot, err := binding.ActiveBranch(repo, branch)
	if err != nil || snapshot.Coordinator != "codex" {
		return codexInstance, err
	}
	if _, hasSlices := args["slices"]; hasSlices {
		if denial := inlineEditDenial(args, snapshot.Contract.Protect, false); denial != nil {
			return denial.Reason, nil
		}
	}
	return "", nil
}
