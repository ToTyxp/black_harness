package cli

import (
	"strings"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func branchContract(args grammar.Namespace) (worktree.BranchContract, error) {
	contract := snapshot.DefaultBranchContract()
	plan, err := SourceFile(args.Values["plan"], "--plan", "branch")
	if err != nil {
		return contract, err
	}
	if plan != "" {
		contract.Plan = &plan
	}
	if model := OptionalText(args, "frozen_model"); model != nil {
		value := strings.TrimFunc(*model, cliWhitespace)
		if value == "" {
			return contract, sliceArgumentError("INVALID_ARGUMENTS", "--frozen-model cannot be blank")
		}
		contract.FrozenModel = &value
	}
	contract.MaxEffort = OptionalText(args, "max_effort")
	contract.MaxAttempts, err = PositiveLimit(args.Values["max_attempts"], "--max-attempts")
	if err != nil {
		return contract, err
	}
	contract.MaxParallel, err = PositiveLimit(args.Values["max_parallel"], "--max-parallel")
	if err != nil {
		return contract, err
	}
	contract.DeadlineTS, err = Deadline(args.Values["deadline_ts"])
	if err != nil {
		return contract, err
	}
	contract.Goal = strings.TrimFunc(Text(args, "goal"), cliWhitespace)
	contract.Gate = Text(args, "gate")
	protect, _ := args.Values["protect"].([]string)
	contract.Protect = append(contract.Protect, protect...)
	contract.AgySessionDir, err = SessionFromPlan(contract.Plan, OptionalText(args, "agy_session"))
	if base := OptionalText(args, "base"); base != nil {
		contract.BaseRef = *base
	}
	return contract, err
}

// HandleBranch checks the input paths and verifier before configuring the
// branch. The returned snapshot, including gate and review evidence, is owned
// by the worktree port and may differ from the requested configuration.
func HandleBranch(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	repo, branch := Text(args, "repo"), Text(args, "branch")
	if err := CheckHostPaths(rt, "branch", map[string]any{"repo": repo, "plan": args.Values["plan"]}); err != nil {
		return nil, 0, err
	}
	if err := CheckVerifiers(rt, "branch", repo, map[string]any{"gate": args.Values["gate"]}); err != nil {
		return nil, 0, err
	}
	contract, err := branchContract(args)
	if err != nil {
		return nil, 0, err
	}
	specified := args.Values["base"] != nil
	options := worktree.BranchConfigureOptions{Reset: Flag(args, "reset"), BaseSpecified: &specified, Coordinator: OptionalText(args, "coordinator")}
	snap, err := rt.OCC.BranchConfigure(repo, branch, contract, options)
	if err != nil {
		return nil, 0, err
	}
	container.RecordRepoRegistration(rt.Ledger, repo)
	status, err := rt.OCC.ResolveChildWorktree(repo, branch)
	if err != nil {
		return nil, 0, err
	}
	receipt, err := AsDict(snap)
	if err != nil {
		return nil, 0, err
	}
	receipt["ok"] = true
	receipt["branch"] = vocab.ShortBranchName(snap.TargetRef)
	receipt["child_wt"] = nil
	if status != nil {
		receipt["child_wt"] = status.ChildWT
	}
	return receipt, 0, nil
}
