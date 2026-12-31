package cli

import (
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func openDelegation(rt *container.RuntimeContainer, args grammar.Namespace, repo, branch string, allow []string) (map[string]any, error) {
	gate := Text(args, "gate")
	if err := CheckVerifiers(rt, "delegate", repo, map[string]any{"gate": gate}); err != nil {
		return nil, err
	}
	attempts, err := PositiveLimit(args.Values["max_attempts"], "--max-attempts")
	if err != nil {
		return nil, err
	}
	parallel, err := PositiveLimit(args.Values["max_parallel"], "--max-parallel")
	if err != nil {
		return nil, err
	}
	deadline, err := Deadline(args.Values["deadline_ts"])
	if err != nil {
		return nil, err
	}
	readPins, _ := args.Values["read_pins"].([]string)
	protect, _ := args.Values["protect"].([]string)
	return rt.OCC.OpenDelegation(repo, worktree.OpenDelegationOptions{
		Branch: branch, DeputyID: Text(args, "deputy_id"), Allow: allow, Goal: Text(args, "goal"), Gate: gate,
		ReadPins: readPins, Protect: protect, MaxEffort: OptionalText(args, "max_effort"),
		MaxAttempts: attempts, MaxParallel: parallel, DeadlineTS: deadline,
	})
}

func HandleDelegate(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	repo, branch := Text(args, "repo"), Text(args, "branch")
	if err := CheckHostPaths(rt, "delegate", map[string]any{"repo": repo}); err != nil {
		return nil, 0, err
	}
	started := time.Now()
	action := Text(args, "action")
	allow, _ := args.Values["allow"].([]string)
	var result map[string]any
	var err error
	switch action {
	case "open":
		result, err = openDelegation(rt, args, repo, branch, allow)
	case "shrink":
		result, err = rt.OCC.ShrinkDelegation(repo, branch, allow)
	case "escalate":
		result, err = rt.OCC.EscalateDelegation(repo, branch, Text(args, "reason"), rt.ConfirmStopped)
	case "takeover":
		result, err = rt.OCC.TakeoverDelegation(repo, branch, Text(args, "draft_sha"))
	case "abort":
		result, err = rt.OCC.AbortDelegation(repo, branch, Text(args, "reason"), rt.ConfirmStopped)
	default:
		invalid := vocab.NewError("cli", "INVALID_ARGUMENTS", "Unknown delegation action")
		invalid.ExitCode = 2
		return nil, 0, invalid
	}
	if err != nil {
		return nil, 0, err
	}
	container.RecordRepoRegistration(rt.Ledger, repo)
	var correlation *string
	if id, ok := result["delegation_id"].(string); ok {
		correlation = &id
	}
	return worktreeReceipt(rt, repo, "delegate_"+action, result, correlation, started)
}
