package securityguard

import (
	"errors"
	"maps"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

var (
	leaseCommands     = flagSet("submit", "wait", "abort")
	branchRunCommands = flagSet("run", "reverify", "recast", "land-batch", "update-spec")
)

func inlineCLIArgs(command guard.ExtractedBbxCommand, repo string) (map[string]any, error) {
	args := make(map[string]any)
	for flag, value := range command.Options {
		key := strings.ReplaceAll(strings.TrimPrefix(flag, "--"), "-", "_")
		args[key] = value
		switch key {
		case "slices", "patch", "protect", "allow":
			if value != "-" {
				decoded, err := jsonstrict.Decode([]byte(value))
				if err != nil {
					return nil, err
				}
				args[key] = decoded
			}
		}
	}
	if repo != "" {
		args["repo"] = repo
	}
	sub := command.Subcommand
	if sub == "merge-main" || sub == "merge-branch" {
		if len(command.Positionals) < 2 {
			return nil, errors.New("missing branch operand")
		}
		args["branch"] = command.Positionals[1]
	}
	if inSet(branchRunCommands, sub) || sub == "status" {
		for i, key := range []string{"run_id", "slice_id"} {
			if i+1 < len(command.Positionals) {
				args[key] = command.Positionals[i+1]
			}
		}
	}
	return args, nil
}

func runBindingDenial(command string, args map[string]any, lock guard.SubagentLock, status guard.BranchWorktreeStatus, binding guard.BranchBindingLookup) string {
	const unverifiable = "BBX run binding cannot be verified."
	run, err := vocab.ParseRunID(args["run_id"], "vocab")
	if err != nil || binding == nil {
		return unverifiable
	}
	var slice vocab.SliceID
	if raw := args["slice_id"]; raw != nil && raw != "" {
		slice, err = vocab.ParseSliceID(raw, "vocab")
		if err != nil {
			return unverifiable
		}
	}
	required, err := effectiveProtect(lock, status)
	if err != nil {
		return unverifiable
	}
	var patch *guard.SlicePatch
	switch command {
	case "status":
		required = []string{}
	case "land-batch":
		// OCC rechecks the live snapshot when it publishes the commits.
		required = slices.Clone(lock.Protect)
	case "update-spec":
		body, ok := args["patch"].(map[string]any)
		if !ok {
			return unverifiable
		}
		patch = &guard.SlicePatch{SliceID: string(slice), Patch: maps.Clone(body)}
	}
	ok, err := binding.RunMatchesBranch(lock.Repo, string(run), lock.Branch, required, patch)
	if err != nil {
		return unverifiable
	}
	if !ok {
		if patch != nil {
			return "BBX scope patch must retain all protected branch globs for the bound run."
		}
		return "BBX run is outside the bound branch or lacks its protected globs."
	}
	return ""
}
