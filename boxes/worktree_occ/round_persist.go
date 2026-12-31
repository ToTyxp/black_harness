package worktree_occ

import (
	"errors"
	"maps"
	"slices"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

// save is called only with the slice transaction held. Reload the persisted
// attempt so a stale runner cannot replace a newer owner.
func (x *roundExecution) save(finished bool, prior *runner.TurnResult) error {
	run, err := x.activeRun()
	if err != nil {
		return err
	}
	item, err := ItemFor(run, x.SID)
	if err != nil {
		return err
	}
	prev := Latest(item)
	if prev == nil || prev["round_id"] != x.attempt["round_id"] || prev["state"] != "started" || prev["owner_pid"] != x.attempt["owner_pid"] {
		return vocab.NewError("round", "ROUND_CONFLICT", x.SID)
	}
	return x.persist(run, item, x.attempt, finished, prior, false)
}

func (x *roundExecution) persist(run, item, attempt map[string]any, finished bool, prior *runner.TurnResult, recovering bool) error {
	row, err := saveRoundLease(run, item, Latest(item), attempt, finished, prior)
	if err != nil {
		return err
	}
	UpdateUsage(item, attempt)
	rounds := item["rounds"].([]any)
	rounds[len(rounds)-1] = attempt
	if finished {
		if row["state"] == "UNKNOWN" {
			delete(attempt, "owner_pid")
		} else {
			stopAttempt(attempt)
		}
		pending, err := PendingRebase(item)
		if err != nil {
			return err
		}
		if pending == nil {
			item["head_sha"] = attempt["head_sha"]
		} else if !recovering {
			if err := x.ops.rebaseFinish(x.State.Primary, run, item, attempt); err != nil {
				return err
			}
		}
		item["session_id"] = budgetValue(ResumableTurnSessionID(attempt))
	}
	_, err = SaveRun(x.State, run)
	return err
}

func (x *roundExecution) audit(attempt map[string]any) (map[string]any, error) {
	pending, err := PendingRebase(x.item)
	if err != nil {
		return nil, err
	}
	if pending != nil {
		if _, err := x.ops.pendingExport(x.Repo, x.run, x.item, false); err != nil {
			return nil, err
		}
	}
	return x.ops.importCandidate(x.Repo, x.run, x.item, attempt)
}

// Settle the interrupted import before deciding whether a turn must be
// synthesized. An existing worker receipt is already authoritative.
func (x *roundExecution) interruptedTurn(prev map[string]any) (map[string]any, error) {
	if err := x.ops.settleImport(x.Repo, x.State, x.run, x.item, prev); err != nil {
		return nil, err
	}
	if turn := roundObject(prev["turn"]); turn != nil {
		return turn, nil
	}
	turn, err := runner.NewTurnResult(runner.TurnResult{ExitCode: vocab.TempFailureExitCode, SessionID: roundOption(prev["session_id"])})
	return roundTurnData(turn), err
}

func (x *roundExecution) recover(prev map[string]any) error {
	turn, err := x.interruptedTurn(prev)
	if err != nil {
		return err
	}
	recovered := maps.Clone(prev)
	maps.Copy(recovered, map[string]any{"turn": turn, "state": "finished", "ok": false, "head_sha": x.item["head_sha"], "reason": "ROUND_INTERRUPTED"})
	if roundText(prev["pinned_oid"]) != "" {
		evidence, err := x.audit(prev)
		if err != nil {
			var domain *vocab.BbxError
			if pending, pendingErr := PendingRebase(x.item); pendingErr != nil || pending != nil || !errors.As(err, &domain) {
				return err
			}
			recovered["recovery_error"] = domain.Payload()
		} else {
			maps.Copy(recovered, evidence)
		}
	}
	return x.persist(x.run, x.item, recovered, true, nil, true)
}

func (x *roundExecution) dispatchTurn() (runner.TurnResult, error) {
	completed := "completed"
	if _, replay := x.attempt["replay_tree"]; x.Reverify || replay {
		return runner.NewTurnResult(runner.TurnResult{OK: true, SessionID: roundOption(x.attempt["session_id"]), WorkerState: &completed})
	}
	if edits, inline := roundObject(x.attempt["spec"])["edits"]; inline && x.attempt["rebase_conflicts"] == nil {
		batch, err := batchedits.ParseBatchEdits(edits, false)
		if err != nil {
			return runner.TurnResult{}, err
		}
		return runner.NewTurnResult(runner.TurnResult{OK: true, WorkerState: &completed, Edits: batch})
	}
	dispatch := workerDispatch{rounds: x.SliceRounds, repo: x.Repo, state: x.State, run: x.run, item: x.item, attempt: x.attempt,
		save: func(previous *runner.TurnResult) error {
			return x.transaction(func() error { return x.save(false, previous) })
		}}
	return dispatch.dispatch(), nil
}

func validConflictResolution(conflicts []any, edits []batchedits.BatchEdit) bool {
	pending := make(map[string]bool)
	for _, row := range conflicts {
		pending[roundText(roundObject(row)["path"])] = true
	}
	for _, e := range edits {
		if _, found := pending[e.Path]; !found || e.Op != "edit" {
			return false
		}
		pending[e.Path] = false
	}
	for _, missing := range pending {
		if missing {
			return false
		}
	}
	return true
}

func (x *roundExecution) exportCandidate(turn runner.TurnResult) error {
	a := x.attempt
	if err := x.transaction(func() error {
		current, err := x.activeRun()
		if err != nil {
			return err
		}
		_, err = RequireOwner(current, roundObject(roundObject(current["slices"])[x.SID]), roundText(a["lease_id"]), "ACTIVE")
		return err
	}); err != nil {
		return err
	}
	if _, conflict := a["conflict_tree"]; conflict {
		conflicts, _ := a["rebase_conflicts"].([]any)
		if !validConflictResolution(conflicts, turn.Edits) {
			return vocab.NewError("rebase", "INVALID_CONFLICT_RESOLUTION", x.SID)
		}
	}
	if prior, ok := a["prior_deliverables"].([]any); ok {
		receipt := roundObject(a["turn"])
		receipt["deliverables"] = append(receipt["deliverables"].([]any), prior...)
	}
	oid, err := x.ops.export(x.Repo, x.run, x.item, a, turn.Edits, roundText(a["replay_tree"]))
	if err != nil {
		return err
	}
	a["pinned_oid"], a["candidate_round_id"] = oid, a["round_id"]
	return nil
}

func (x *roundExecution) verifyCandidate(turn runner.TurnResult) error {
	a := x.attempt
	if ResultUnknown(roundObject(a["turn"])) {
		return vocab.NewError("lease", "RESULT_UNKNOWN", "")
	}
	completed := turn.OK && budgetValue(turn.WorkerState) == "completed"
	if !x.Reverify && completed {
		if err := x.exportCandidate(turn); err != nil {
			return err
		}
	}
	if budgetValue(turn.WorkerState) == "blocked" {
		if err := x.ops.reuse(x.item, a); err != nil {
			return err
		}
	}
	// Persist the exact candidate before auditing it. Recovery must never
	// consult a mutable draft to reconstruct a reported result.
	pinned := roundText(a["pinned_oid"])
	err := x.transaction(func() error {
		if err := x.save(false, nil); err != nil {
			return err
		}
		if pinned != "" {
			evidence, err := x.audit(a)
			if err != nil {
				return err
			}
			maps.Copy(a, evidence)
		}
		return nil
	})
	if err != nil {
		return err
	}
	if pinned != "" && completed {
		result := x.ops.verify(x.Repo, pinned, roundText(roundObject(a["spec"])["verify_cmd"]))
		record, err := RecordMap(result)
		if err == nil {
			a["ok"], a["reason"] = result.OK, result.Reason
			local := maps.Clone(record)
			if paths, ok := record["matched_repo_paths"].([]any); ok {
				local["matched_repo_paths"] = slices.Clone(paths)
			}
			a["verify"], a["local_verify"] = record, local
		}
		return err
	}
	return nil
}

func (x *roundExecution) runAttempt() error {
	turn, err := x.dispatchTurn()
	if err != nil {
		return err
	}
	a := x.attempt
	reason := turn.Reason
	if reason == "" {
		reason = "WORKER_NOT_COMPLETED"
	}
	maps.Copy(a, map[string]any{"turn": roundTurnData(turn), "worker_state": budgetValue(turn.WorkerState), "summary": turn.Summary,
		"ok": false, "staged": false, "head_sha": x.item["head_sha"], "fence_ok": nil, "delta_commits": []any{}, "reason": reason})
	if err := x.verifyCandidate(turn); err != nil {
		var domain *vocab.BbxError
		if !errors.As(err, &domain) {
			return err
		}
		if domain.Phase == "audit" || domain.Phase == "git_fence" || domain.Phase == "worktree" {
			a["fence_ok"] = false
		}
		a["failure"], a["reason"] = domain.Payload(), domain.Code
	}
	a["state"] = "finished"
	return nil
}
