package worktree_occ

import (
	"fmt"
	"slices"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func budgetRejected(message string) error {
	err := vocab.NewError("budget", "BUDGET_REJECTED", message)
	err.ExitCode = 2
	return err
}

func deadlineReached(deadline *float64) bool {
	return deadline != nil && float64(time.Now().UnixNano())/1e9 >= *deadline
}

// CheckBudget checks explicit overrides only. The spec may set the effort later.
func CheckBudget(contract worktree.BranchContract, model, effort *string, attempts vocab.Integer) error {
	policy, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{Model: model, Effort: effort})
	if err != nil {
		return budgetRejected(err.Error())
	}
	if attempts.Compare(vocab.Integer{}) <= 0 || contract.MaxAttempts != nil && attempts.Compare(*contract.MaxAttempts) > 0 ||
		deadlineReached(contract.DeadlineTS) ||
		model != nil && contract.FrozenModel != nil && *model != *contract.FrozenModel ||
		effort != nil && contract.MaxEffort != nil && slices.Index(policy.AllowedEfforts, *policy.Effort) > slices.Index(policy.AllowedEfforts, *contract.MaxEffort) {
		return budgetRejected("")
	}
	return nil
}

func budgetValue[T any](value *T) any {
	if value == nil {
		return nil
	}
	return *value
}

func sameBudgetLimit(raw any, limit *vocab.Integer) bool {
	if limit == nil {
		return raw == nil
	}
	n, ok := jsonstrict.IntegerValue(raw)
	return ok && n.Compare(*limit) == 0
}

func sameBudget(limits map[string]any, contract worktree.BranchContract) bool {
	deadline := limits["deadline_ts"]
	if ts, ok := deadline.(int); ok {
		deadline = float64(ts)
	}
	return limits["frozen_model"] == budgetValue(contract.FrozenModel) &&
		limits["max_effort"] == budgetValue(contract.MaxEffort) &&
		sameBudgetLimit(limits["max_attempts"], contract.MaxAttempts) &&
		sameBudgetLimit(limits["max_parallel"], contract.MaxParallel) &&
		deadline == budgetValue(contract.DeadlineTS)
}

func freezeBudgetField[T any](value *T) *T {
	if value == nil {
		return nil
	}
	frozen := *value
	return &frozen
}

// CheckDispatch ties the reservation to the original branch limits. A
// deterministic replay waives only the worker-attempt quota. Callers pass
// model and effort resolved by modelpolicy.ResolveRoleTurnPolicy.
func CheckDispatch(run, item map[string]any, contract worktree.BranchContract, deterministic bool, model, effort *string) (map[string]any, string, error) {
	limits := run["branch_contract"].(map[string]any)
	if !sameBudget(limits, contract) {
		return nil, "", vocab.NewError("budget", "BRANCH_BUDGET_CHANGED", run["target_ref"].(string))
	}
	cap := modelpolicy.AutoEscalateMaxEffort()
	if contract.MaxEffort != nil {
		cap = *contract.MaxEffort
	}
	if contract.FrozenModel != nil && model != nil && *model != *contract.FrozenModel {
		return nil, "", vocab.NewError("budget", "BUDGET_MODEL_MISMATCH", *model)
	}
	if effort != nil {
		levels := modelpolicy.Default().Roles["worker"].AllowedEfforts
		if slices.Index(levels, *effort) > slices.Index(levels, cap) {
			return nil, "", vocab.NewError("budget", "BUDGET_EFFORT_EXCEEDED", *effort)
		}
	}
	if deadlineReached(contract.DeadlineTS) {
		return nil, "", vocab.NewError("budget", "BUDGET_DEADLINE_EXCEEDED", "")
	}
	if !deterministic && contract.MaxAttempts != nil && contract.MaxAttempts.Compare(vocab.IntegerOf(item["attempts_used"].(int))) <= 0 {
		return nil, "", vocab.NewError("budget", "BUDGET_ATTEMPTS_EXHAUSTED", "")
	}
	return limits, cap, nil
}

func Envelope(run, item map[string]any, model, effort *string, requested vocab.Integer, contract worktree.BranchContract, deterministic bool) (runner.BudgetEnvelope, error) {
	_, cap, err := CheckDispatch(run, item, contract, deterministic, model, effort)
	if err != nil {
		return runner.BudgetEnvelope{}, err
	}
	if contract.FrozenModel != nil {
		model = contract.FrozenModel
	}
	if contract.MaxAttempts != nil && !deterministic {
		requested = requested.Min(contract.MaxAttempts.SubInt(item["attempts_used"].(int)))
	}
	parallel := worktree.F3MaxParallelSlots
	if contract.MaxParallel != nil {
		var ok bool
		parallel, ok = contract.MaxParallel.Min(vocab.IntegerOf(parallel)).Int()
		if !ok {
			return runner.BudgetEnvelope{}, budgetRejected("")
		}
	}
	rounds := item["rounds"].([]any)
	key := fmt.Sprintf("%s:%s:%s:%d:%d", run["instance_id"], run["run_id"], item["slice_id"], item["generation"], len(rounds)+1)
	return runner.BudgetEnvelope{FrozenModel: freezeBudgetField(model), MaxEffort: cap, MaxAttempts: requested, MaxParallel: parallel, DeadlineTS: freezeBudgetField(contract.DeadlineTS), AttemptID: key}, nil
}
