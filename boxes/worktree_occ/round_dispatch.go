package worktree_occ

import (
	"errors"
	"fmt"
	"maps"
	"os"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

// roundOps is the Git and lease boundary of the round state machine. An
// execution has a private copy, including the callbacks used during recovery.
type roundOps struct {
	checkInstance   func(*State, string, string) (worktree.BranchInstanceSnapshot, error)
	settleImport    func(string, *State, map[string]any, map[string]any, map[string]any) error
	rebasePrepare   func(string, map[string]any, map[string]any, worktree.BranchInstanceSnapshot) (map[string]any, error)
	rebaseFinish    func(string, map[string]any, map[string]any, map[string]any) error
	recastReady     func(string, *State, map[string]any, string, map[string]any, func(string) error) error
	stage           func(string, *State, string, string) (map[string]any, error)
	receipt         func(string, *State, string, string, map[string]any, bool) (map[string]any, error)
	pendingExport   func(string, map[string]any, map[string]any, bool) (map[string]any, error)
	importCandidate func(string, map[string]any, map[string]any, map[string]any) (map[string]any, error)
	export          func(string, map[string]any, map[string]any, map[string]any, []batchedits.BatchEdit, string) (string, error)
	reuse           func(map[string]any, map[string]any) error
	inheritPins     func(map[string]any, map[string]any, []string) error
	poolLost        func(*State, string, string) error
	verify          func(string, string, string) worktree.VerifyResult
}

type roundExecution struct {
	*SliceRounds
	RoundRequest
	ops                roundOps
	run, item, attempt map[string]any
}

func (x *roundExecution) transaction(use func() error) error {
	release, err := x.State.Locks().SliceTransaction(x.RunID, x.SID, true)
	if err != nil {
		return err
	}
	defer release()
	return use()
}

func (x *roundExecution) activeRun() (map[string]any, error) {
	run, err := x.State.Run(x.RunID, true)
	if err != nil {
		return nil, err
	}
	_, err = RequireActiveBranch(x.State, roundText(run["target_ref"]), run, nil)
	return run, err
}

func (x *roundExecution) execute() (map[string]any, error) {
	if x.MaxAttempts.Compare(vocab.IntegerOf(1)) < 0 {
		return nil, vocab.NewError("run", "INVALID_MAX_ATTEMPTS", "Expected a positive integer")
	}
	if !x.Reverify && x.Model != nil {
		if _, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{Model: x.Model}); err != nil {
			return nil, vocab.NewError("run", "INVALID_MODEL", err.Error())
		}
	}
	var receipt map[string]any
	err := x.transaction(func() error {
		var err error
		receipt, err = x.begin()
		return err
	})
	if err != nil || receipt != nil {
		return receipt, err
	}
	err = x.runAttempt()
	if err == nil && roundPoolLost(roundObject(x.attempt["turn"])) {
		err = x.ops.poolLost(x.State, roundText(roundObject(x.attempt["turn"])["pool_instance_id"]), roundText(x.attempt["lease_id"]))
	}
	if err == nil {
		err = x.transaction(func() error {
			if err := x.save(true, nil); err != nil {
				return err
			}
			var err error
			receipt, err = x.ops.receipt(x.Repo, x.State, x.RunID, x.SID, x.attempt, x.AutoStage)
			return err
		})
	}
	if err != nil {
		cleanup := x.transaction(func() error { return releaseInterrupted(x.State, x.RunID, x.SID, x.attempt) })
		return nil, errors.Join(err, cleanup)
	}
	return receipt, nil
}

func (x *roundExecution) begin() (map[string]any, error) {
	run, err := x.activeRun()
	if err != nil {
		return nil, err
	}
	x.run = run
	if item := roundObject(roundObject(run["slices"])[x.SID]); item != nil {
		if err := RequireIdle(item); err != nil {
			return nil, err
		}
		if x.LeaseID != nil {
			if _, err := RequireOwner(run, item, *x.LeaseID, "ACTIVE"); err != nil {
				return nil, err
			}
		} else {
			if err := PrepareManual(run, item); err != nil {
				return nil, err
			}
			if !x.Reverify {
				if err := x.ops.recastReady(x.Repo, x.State, run, x.SID, item, x.fence); err != nil {
					return nil, err
				}
			}
		}
	}
	item, err := ItemFor(run, x.SID)
	if err != nil {
		return nil, err
	}
	x.item = item
	if pending := roundText(item["pending_stage"]); x.Reverify && x.AutoStage && pending != "" && roundText(item["staged_oid"]) == "" {
		return x.resumeStage(pending)
	}
	if !x.Reverify {
		if _, err := workerPolicy(x.RoundRequest, run, item); err != nil {
			return nil, err
		}
	}
	if err := x.start(); err != nil {
		return nil, err
	}
	x.attempt["note"] = x.Note
	if _, found := x.attempt["findings"]; !found {
		x.attempt["findings"] = budgetValue(x.Findings)
	}
	return nil, nil
}

func (x *roundExecution) resumeStage(pending string) (map[string]any, error) {
	number, err := validateRoundPreflight(x.run, x.item, x.ExpectRound, x.Continuation)
	if err != nil {
		return nil, err
	}
	attempt := Latest(x.item)
	if x.ExpectRound != nil && (attempt["round_id"] != fmt.Sprintf("r%d", number) || attempt["pinned_oid"] != pending) {
		return nil, vocab.NewError("round", "ROUND_CONFLICT", fmt.Sprintf("Pending stage does not match r%d", number))
	}
	staged, err := x.ops.stage(x.Repo, x.State, x.RunID, x.SID)
	if err != nil {
		return nil, err
	}
	receipt := map[string]any{}
	maps.Copy(receipt, attempt)
	maps.Copy(receipt, staged)
	receipt["resumed_pending_stage"] = true
	return receipt, nil
}

func (x *roundExecution) start() error {
	pending, err := PendingRebase(x.item)
	if err != nil {
		return err
	}
	rebasing := x.RebaseTarget || x.Continuation && pending != nil
	if err := RequireOpen(x.run, x.item, rebasing, false); err != nil {
		return err
	}
	number, err := validateRoundPreflight(x.run, x.item, x.ExpectRound, x.Continuation)
	if err != nil {
		return err
	}
	resume := x.Continuation || x.Findings != nil && *x.Findings != "" || x.RebaseTarget
	prev := Latest(x.item)
	if prev["state"] == "started" {
		canVerify := x.Reverify && (prev["dispatch_kind"] == "reverify" || roundObject(prev["turn"])["worker_state"] == "completed")
		if !resume && !canVerify && !(x.WorkRetry && canContinueWork(prev)) {
			return vocab.NewError("round", "ROUND_INTERRUPTED", roundText(prev["round_id"]))
		}
		if err := x.recover(prev); err != nil {
			return err
		}
		prev = Latest(x.item)
	}
	if err := x.ops.settleImport(x.Repo, x.State, x.run, x.item, nil); err != nil {
		return err
	}
	var snapshot worktree.BranchInstanceSnapshot
	if !x.Reverify {
		snapshot, err = x.ops.checkInstance(x.State, roundText(x.run["target_ref"]), roundText(x.run["instance_id"]))
		if err != nil {
			return err
		}
	}
	var rebase map[string]any
	if rebasing {
		rebase, err = x.ops.rebasePrepare(x.Repo, x.run, x.item, snapshot)
		if err != nil {
			return err
		}
	}
	resume, findings, err := resumeRound(x.item, prev, x.WorkRetry, resume)
	if err != nil {
		return err
	}
	if err := x.initAttempt(rebasing, rebase, resume); err != nil {
		return err
	}
	if findings != nil {
		x.attempt["findings"] = *findings
	}
	if _, recovered := x.item["recovery"]; recovered && !rebasing {
		x.item["generation"] = x.item["generation"].(int) + 1
	}
	x.attempt["runner_authority"] = runner.RunnerAuthorityFor(x.configDir)
	if err := authorizeRound(x.RoundRequest, x.run, x.item, x.attempt, number, rebase, snapshot); err != nil {
		return err
	}
	x.attempt["started_at"] = UTCNow()
	x.attempt["owner_pid"] = os.Getpid()
	x.item["rounds"] = append(x.item["rounds"].([]any), x.attempt)
	if _, err := SaveRun(x.State, x.run); err != nil {
		return errors.Join(err, releaseInterrupted(x.State, x.RunID, x.SID, x.attempt))
	}
	return nil
}

func (x *roundExecution) initAttempt(rebasing bool, rebase map[string]any, resume bool) error {
	item := x.item
	base := SliceBase(x.run, item)
	expected := item["head_sha"]
	if rebasing {
		pending, err := PendingRebase(item)
		if err != nil {
			return err
		}
		base = roundText(pending["target_tip"])
		expected = base
	}
	if x.Reverify && !canReverify(item, base) {
		return vocab.NewError("reverify", "NO_COMPLETED_CANDIDATE", reverifyDenial(item, base))
	}
	next := map[string]any{"dynamic_read_pins": []any{}}
	maps.Copy(next, rebase)
	maps.Copy(next, map[string]any{
		"round_id": fmt.Sprintf("r%d", len(item["rounds"].([]any))+1), "state": "started",
		"spec_version": item["spec_version"], "spec": item["spec"], "expected_head_sha": expected,
		"base_sha": base, "dispatch_kind": "worker", "session_id": nil,
	})
	x.attempt = next
	if (resume || x.Reverify) && !x.FreshSession {
		next["session_id"] = item["session_id"]
	}
	if x.Reverify {
		next["dispatch_kind"] = "reverify"
		return x.ops.reuse(item, next)
	}
	if roundText(next["session_id"]) != "" {
		source := lastWorkerRound(item)
		if source == nil || budgetValue(ResumableTurnSessionID(source)) != next["session_id"] {
			return vocab.NewError("audit", "CANDIDATE_REBUILD_REQUIRED", "No matching worker session")
		}
		var resolved []string
		conflicts, _ := rebase["rebase_conflicts"].([]any)
		for _, row := range conflicts {
			resolved = append(resolved, roundText(roundObject(row)["path"]))
		}
		return x.ops.inheritPins(next, source, resolved)
	}
	return nil
}
