package worktree_occ

import (
	"fmt"
	"os"
	"reflect"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// A submitted reservation is valid only under the same branch contract,
// attempt ID and remaining envelope that were captured at submission.
func checkRoundReservation(request RoundRequest, run, item, attempt map[string]any, snapshot worktree.BranchInstanceSnapshot, budget runner.BudgetEnvelope) error {
	row, err := RequireOwner(run, item, *request.LeaseID, "ACTIVE")
	if err != nil {
		return err
	}
	if snapshot.ContractVersion != run["contract_version"] {
		return vocab.NewError("lease", "BRANCH_CONTRACT_CHANGED", request.SID)
	}
	attempt["preflight_reserved"] = item["preflight_reserved"]
	var reserved runner.BudgetEnvelope
	if err := DecodeRecord(roundObject(item["reservation"]), &reserved); err != nil || !reflect.DeepEqual(reserved, budget) || row["attempt_id"] != budget.AttemptID {
		return vocab.NewError("lease", "LEASE_MISMATCH", request.SID)
	}
	return nil
}

func deterministicRound(attempt, rebase map[string]any) bool {
	_, replay := attempt["replay_tree"]
	_, inline := roundObject(attempt["spec"])["edits"]
	return replay || inline && len(rebase) == 0
}

func reserveRoundBudget(request RoundRequest, run, item, attempt, rebase map[string]any, snapshot worktree.BranchInstanceSnapshot) error {
	policy, err := workerPolicy(request, run, item)
	if err != nil {
		return err
	}
	deterministic := deterministicRound(attempt, rebase)
	budget, err := Envelope(run, item, policy.Model, policy.Effort, request.MaxAttempts, snapshot.Contract, deterministic)
	if err != nil {
		return err
	}
	if request.LeaseID != nil {
		if err := checkRoundReservation(request, run, item, attempt, snapshot, budget); err != nil {
			return err
		}
	} else if !deterministic {
		exceeded, err := ParallelLimitReached(request.State, run, 1)
		if err != nil {
			return err
		}
		if exceeded {
			pending, err := PendingRebase(item)
			if err != nil {
				return err
			}
			if pending != nil {
				return vocab.NewError("budget", "BUDGET_PARALLEL_EXCEEDED", "")
			}
			attempt["reason"] = "BUDGET_PARALLEL_EXCEEDED"
		}
	}
	if err := PrepareBudget(item, attempt, budget); err != nil {
		return err
	}
	attempt["effort"] = budgetValue(policy.Effort)
	return nil
}

func authorizeRound(request RoundRequest, run, item, attempt map[string]any, number int, rebase map[string]any, snapshot worktree.BranchInstanceSnapshot) error {
	if !request.Reverify {
		if err := reserveRoundBudget(request, run, item, attempt, rebase, snapshot); err != nil {
			return err
		}
	}
	if roundText(attempt["reason"]) != "" {
		return nil
	}
	if request.LeaseID == nil {
		var scope worktree.SliceScope
		if err := DecodeRecord(roundObject(roundObject(item["spec"])["scope"]), &scope); err != nil {
			return err
		}
		if err := RequireAvailable(request.State, run, scope.Allowed, ""); err != nil {
			return err
		}
		key := fmt.Sprintf("%s:%s:%d", request.RunID, request.SID, number+1)
		if !request.Reverify {
			key = roundText(roundObject(attempt["budget"])["attempt_id"])
		}
		var pins struct {
			Reads []worktree.ReadPin `json:"read_pins"`
		}
		if recovery := roundObject(item["recovery"]); recovery != nil {
			if err := DecodeRecord(map[string]any{"read_pins": recovery["read_pins"]}, &pins); err != nil {
				return err
			}
		}
		NewLease(run, item, key, key, pins.Reads)
	}
	row := roundObject(item["lease"])
	attempt["lease_id"], attempt["generation"] = row["lease_id"], row["generation"]
	return nil
}

func matchesPreviousTurn(row map[string]any, prior *runner.TurnResult) bool {
	return roundText(row["pool_instance_id"]) != "" && roundText(row["turn_id"]) != "" &&
		row["thread_id"] == budgetValue(prior.SessionID) &&
		(prior.PoolInstanceID == nil || row["pool_instance_id"] == *prior.PoolInstanceID) &&
		(prior.TurnID == nil || row["turn_id"] == *prior.TurnID)
}

func saveRoundLease(run, item, previous, attempt map[string]any, finished bool, prior *runner.TurnResult) (map[string]any, error) {
	id := roundText(attempt["lease_id"])
	if id == "" || !IsValidPID(attempt["owner_pid"]) {
		return nil, nil
	}
	expected := "ACTIVE"
	if finished && roundPoolLost(roundObject(attempt["turn"])) {
		expected = "UNKNOWN"
	}
	row, err := RequireOwner(run, item, id, expected)
	if err != nil {
		return nil, err
	}
	if count := len(AllAttemptStates(previous)); count > 0 && len(AllAttemptStates(attempt)) > count {
		if prior != nil && !matchesPreviousTurn(row, prior) {
			return nil, vocab.NewError("lease", "POOL_BINDING_MISMATCH", roundText(item["slice_id"]))
		}
		keys, err := Authorizations(previous)
		if err != nil {
			return nil, err
		}
		known := roundObject(attempt["prior_turn_ids"])
		if known == nil {
			known = map[string]any{}
			attempt["prior_turn_ids"] = known
		}
		known[keys[len(keys)-1]] = row["turn_id"]
		row["turn_id"] = nil
	}
	if finished {
		if err := Finish(item, attempt); err != nil {
			return nil, err
		}
	}
	return row, nil
}

func releaseInterrupted(state *State, runID, sid string, attempt map[string]any) error {
	run, err := state.Run(runID, true)
	if err != nil {
		return err
	}
	item := roundObject(roundObject(run["slices"])[sid])
	row := Latest(item)
	if row == nil || row["round_id"] != attempt["round_id"] || row["lease_id"] != attempt["lease_id"] ||
		row["state"] != "started" || row["owner_pid"] != os.Getpid() {
		return nil
	}
	delete(row, "owner_pid")
	lease := roundObject(item["lease"])
	if _, reserved := item["reservation"]; lease["state"] == "ACTIVE" && !reserved {
		if _, reported := row["turn"]; !reported && len(AllAttemptStates(row)) > 0 {
			Transition(lease, "UNKNOWN", "ROUND_INTERRUPTED", nil)
		} else {
			delete(item, "lease")
		}
	}
	_, err = SaveRun(state, run)
	return err
}
