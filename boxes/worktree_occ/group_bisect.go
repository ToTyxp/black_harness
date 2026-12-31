package worktree_occ

import (
	"errors"
	"fmt"
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type GroupCandidate struct {
	SliceID, LeaseID, SourceOID, Ref, VerifyCmd string
	Scope                                       map[string]any
	LandedOID                                   string
	LocalOK                                     bool
}

type GroupObligation struct{ SliceID, Command string }
type GroupProof struct{ TreeOID, Command string }

type BisectOutcome struct {
	Healthy                                 []GroupCandidate
	Failed                                  *GroupCandidate
	FailedResult, Attribution, GroupResults map[string]any
	VerifiedPriorCommands                   []string
}

// Wire lists keep the same dynamic type before and after durable JSON storage.
func evidenceStrings(values []string) []any {
	out := make([]any, len(values))
	for i, v := range values {
		out[i] = v
	}
	return out
}

func VerifyDict(r worktree.VerifyResult) map[string]any {
	return map[string]any{
		"ok": r.OK, "exit_code": r.ExitCode, "command": r.Command, "output_tail": r.OutputTail,
		"reason": r.Reason, "vacuous": r.Vacuous, "matched_repo_paths": evidenceStrings(r.MatchedRepoPaths),
		"setup_ms": r.SetupMS, "exec_ms": r.ExecMS, "postcheck_ms": r.PostcheckMS, "queue_wait_ms": r.QueueWaitMS,
	}
}

func attribution(kind, oid, command string, owners []string) map[string]any {
	return map[string]any{"failure_class": kind, "tree_oid": oid, "failed_cmd": command, "contributing_slices": evidenceStrings(owners)}
}

func obligationOwners(obligations []GroupObligation, cmd string) []string {
	var owners []string
	for _, item := range obligations {
		if item.Command == cmd && !slices.Contains(owners, item.SliceID) {
			owners = append(owners, item.SliceID)
		}
	}
	return owners
}

func incompleteVerification(v worktree.VerifyResult) bool {
	return v.Reason == "VERIFY_SETUP_FAILED" || v.Reason == "VERIFY_EXECUTION_FAILED" || v.Reason == "VERIFY_POSTCHECK_FAILED"
}

func executedFailure(v worktree.VerifyResult) bool {
	return !v.OK && (!incompleteVerification(v) || v.Reason == "VERIFY_POSTCHECK_FAILED" && v.ExitCode != 0)
}

func groupCommands(prior []GroupObligation, items []GroupCandidate) []string {
	commands := make(map[string]bool)
	for _, p := range prior {
		commands[p.Command] = true
	}
	for _, item := range items {
		commands[item.VerifyCmd] = true
	}
	return slices.Sorted(maps.Keys(commands))
}

type groupEvaluation struct {
	repo, base, tip string
	group           []GroupCandidate
	prior           []GroupObligation
	passed          map[GroupProof]bool
	memo            map[GroupProof]worktree.VerifyResult
	verify          func(repo, oid string, commands []string, limit *int) (map[string]worktree.VerifyResult, error)
	replay          func(repo, tip, parent, source string, scope map[string]any) (string, error)
}

// EvaluateGroup checks the terminal tree first. On failure it narrows the
// first failing prefix, then probes the newly added member in isolation.
func EvaluateGroup(repo, base, tip string, prior []GroupObligation, passed map[GroupProof]bool, group []GroupCandidate) (BisectOutcome, error) {
	g := groupEvaluation{repo: repo, base: base, tip: tip, prior: prior, passed: passed, group: group, verify: VerifyMany, replay: Replay}
	return g.evaluate()
}

func (g *groupEvaluation) evaluate() (BisectOutcome, error) {
	g.memo = map[GroupProof]worktree.VerifyResult{}
	passed := map[GroupProof]bool{}
	maps.Copy(passed, g.passed)
	g.passed = passed
	for _, item := range g.group {
		if item.LocalOK {
			g.passed[GroupProof{item.SourceOID, item.VerifyCmd}] = true
		}
	}
	rank := len(g.group)
	if rank == 0 {
		// No group candidate can own a failure at this tip.
		commands := groupCommands(g.prior, nil)
		failure, err := g.check(g.tip, commands)
		if failure != nil {
			return BisectOutcome{}, fmt.Errorf("cannot attribute failed prior command %q to an empty group", failure.Command)
		}
		return BisectOutcome{GroupResults: map[string]any{}, VerifiedPriorCommands: commands}, err
	}
	failed, err := g.prefix(rank)
	if err != nil {
		return BisectOutcome{}, err
	}
	if failed == nil {
		return g.healthy(rank), nil
	}
	lo := 0
	for lo+1 < rank {
		mid := (lo + rank) / 2
		result, err := g.prefix(mid)
		if err != nil {
			return BisectOutcome{}, err
		}
		if result == nil {
			lo = mid
		} else {
			rank = mid
			failed = result
		}
	}
	info, report, err := g.attribute(rank, *failed)
	if err != nil {
		return BisectOutcome{}, err
	}
	outcome := g.healthy(rank - 1)
	item := g.group[rank-1]
	outcome.Failed = &item
	outcome.FailedResult = VerifyDict(report)
	outcome.Attribution = info
	return outcome, nil
}

func (g *groupEvaluation) healthy(n int) BisectOutcome {
	out := BisectOutcome{Healthy: slices.Clone(g.group[:n]), GroupResults: map[string]any{}, VerifiedPriorCommands: []string{}}
	if n == 0 {
		return out
	}
	oid := g.group[n-1].LandedOID
	for _, item := range out.Healthy {
		out.GroupResults[item.SliceID] = VerifyDict(g.memo[GroupProof{oid, item.VerifyCmd}])
	}
	for _, cmd := range groupCommands(g.prior, nil) {
		if g.memo[GroupProof{oid, cmd}].OK {
			out.VerifiedPriorCommands = append(out.VerifiedPriorCommands, cmd)
		}
	}
	return out
}

func (g *groupEvaluation) prefix(n int) (*worktree.VerifyResult, error) {
	return g.check(g.group[n-1].LandedOID, groupCommands(g.prior, g.group[:n]))
}

func (g *groupEvaluation) check(oid string, commands []string) (*worktree.VerifyResult, error) {
	var pending []string
	for _, cmd := range commands {
		if _, found := g.memo[GroupProof{oid, cmd}]; !found {
			pending = append(pending, cmd)
		}
	}
	if len(pending) > 0 {
		results, err := g.verify(g.repo, oid, pending, nil)
		if err != nil {
			return nil, err
		}
		for _, cmd := range pending {
			g.memo[GroupProof{oid, cmd}] = results[cmd]
		}
	}
	return g.firstFailure(oid, commands), nil
}

func (g *groupEvaluation) firstFailure(oid string, commands []string) *worktree.VerifyResult {
	for _, cmd := range commands {
		result := g.memo[GroupProof{oid, cmd}]
		if !result.OK {
			return &result
		}
	}
	return nil
}

func (g *groupEvaluation) incomplete(oid string, commands []string) bool {
	for _, cmd := range commands {
		if incompleteVerification(g.memo[GroupProof{oid, cmd}]) {
			return true
		}
	}
	return false
}

func (g *groupEvaluation) priorFailure(commands []string) bool {
	for _, item := range g.group {
		for _, cmd := range commands {
			if result, ok := g.memo[GroupProof{item.LandedOID, cmd}]; ok && executedFailure(result) {
				return true
			}
		}
	}
	return false
}

func (g *groupEvaluation) checkBaseline(commands []string) (*worktree.VerifyResult, error) {
	failed, err := g.check(g.tip, commands)
	if err != nil || failed == nil {
		return failed, err
	}
	for _, cmd := range commands {
		key := GroupProof{g.tip, cmd}
		result := g.memo[key]
		if executedFailure(result) && !g.passed[key] {
			return nil, vocab.NewError("lease", "BASELINE_VERIFY_FAILED", fmt.Sprintf("%s %s\n%s", g.tip, cmd, result.OutputTail))
		}
	}
	return failed, nil
}

func groupRegression(oid string, failure worktree.VerifyResult, prior []GroupObligation, sid string) (map[string]any, worktree.VerifyResult, error) {
	owners := append(obligationOwners(prior, failure.Command), sid)
	return attribution("regression_obligation", oid, failure.Command, owners), failure, nil
}

func (g *groupEvaluation) attribute(rank int, failed worktree.VerifyResult) (map[string]any, worktree.VerifyResult, error) {
	candidate := g.group[rank-1]
	oid, sid := candidate.LandedOID, candidate.SliceID
	priorCmds := groupCommands(g.prior, nil)
	incomplete := g.incomplete(oid, groupCommands(g.prior, g.group[:rank]))
	var baseline *worktree.VerifyResult
	if rank == 1 && len(priorCmds) > 0 && (!incomplete || g.priorFailure(priorCmds)) {
		var err error
		baseline, err = g.checkBaseline(priorCmds)
		if err != nil {
			return nil, failed, err
		}
	}
	if incomplete {
		return nil, failed, nil
	}
	if baseline != nil {
		if g.incomplete(g.tip, priorCmds) {
			return nil, *baseline, nil
		}
		return attribution("nondeterministic_command", g.tip, baseline.Command, []string{sid}), *baseline, nil
	}
	if g.passed[GroupProof{oid, failed.Command}] {
		return attribution("nondeterministic_command", oid, failed.Command, []string{sid}), failed, nil
	}
	obligations := slices.Clone(g.prior)
	for _, item := range g.group[:rank-1] {
		obligations = append(obligations, GroupObligation{item.SliceID, item.VerifyCmd})
	}
	regression := g.firstFailure(oid, groupCommands(obligations, nil))
	if rank == 1 {
		if regression != nil {
			return groupRegression(oid, *regression, obligations, sid)
		}
		return attribution("interaction_failure", oid, failed.Command, []string{sid}), failed, nil
	}
	return g.probe(rank, failed, obligations, regression)
}

func (g *groupEvaluation) probe(rank int, failed worktree.VerifyResult, obligations []GroupObligation, regression *worktree.VerifyResult) (map[string]any, worktree.VerifyResult, error) {
	candidate := g.group[rank-1]
	oid, sid := candidate.LandedOID, candidate.SliceID
	var contributors []string
	for _, item := range g.group[:rank] {
		contributors = append(contributors, item.SliceID)
	}
	probe, err := g.replay(g.repo, g.tip, g.base, candidate.SourceOID, candidate.Scope)
	if err != nil {
		var e *vocab.BbxError
		if !errors.As(err, &e) || e.Code != "BATCH_CONFLICT" && e.Code != "EMPTY_DELTA" {
			return nil, failed, err
		}
		return attribution("inconclusive_attribution", oid, failed.Command, contributors), failed, nil
	}
	commands := groupCommands(g.prior, []GroupCandidate{candidate})
	evidence, err := g.check(probe, commands)
	if err != nil {
		return nil, failed, err
	}
	if evidence == nil {
		return attribution("multi_candidate_interaction", oid, failed.Command, contributors), failed, nil
	}
	if !g.incomplete(probe, commands) {
		for _, cmd := range commands {
			key := GroupProof{probe, cmd}
			if g.passed[key] && !g.memo[key].OK {
				return attribution("nondeterministic_command", probe, cmd, []string{sid}), g.memo[key], nil
			}
		}
		if regression != nil && g.firstFailure(probe, groupCommands(g.prior, nil)) != nil {
			return groupRegression(oid, *regression, obligations, sid)
		}
		own := g.memo[GroupProof{probe, candidate.VerifyCmd}]
		if !own.OK {
			return attribution("interaction_failure", probe, candidate.VerifyCmd, []string{sid}), own, nil
		}
	}
	owners := obligationOwners(g.prior, evidence.Command)
	for _, id := range contributors {
		if !slices.Contains(owners, id) {
			owners = append(owners, id)
		}
	}
	result := attribution("inconclusive_attribution", oid, failed.Command, owners)
	result["probe_failure"] = map[string]any{"tree_oid": probe, "failed_cmd": evidence.Command, "verify": VerifyDict(*evidence)}
	return result, failed, nil
}
