package worktree_occ

import (
	"context"
	"errors"
	"maps"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type SliceRounds struct {
	workerTurn   worktree.WorkerTurnCallable
	workerEvents *worktree.WorkerEvents
	bindLease    func(string, runner.PoolBinding, string) error
	configDir    string
	fence        worktree.GitFenceCallable
}

func NewSliceRounds(turn worktree.WorkerTurnCallable, events *worktree.WorkerEvents, bindLease func(string, runner.PoolBinding, string) error, configDir string, fence worktree.GitFenceCallable) *SliceRounds {
	return &SliceRounds{turn, events, bindLease, configDir, fence}
}

// save persists the active attempt inside a short slice transaction. The
// worker call itself never runs while the transaction is held.
type workerDispatch struct {
	rounds             *SliceRounds
	repo               string
	state              *State
	run, item, attempt map[string]any
	save               func(previous *runner.TurnResult) error
}

func workerFailure(turn runner.TurnResult, err error) runner.TurnResult {
	var e *vocab.BbxError
	if !errors.As(err, &e) {
		return runner.TurnResult{ExitCode: 1, Phase: "context", Reason: "INVALID_CONTEXT", Detail: err.Error()}
	}
	turn.OK = false
	turn.ExitCode, turn.Phase, turn.Reason, turn.Detail = e.ExitCode, e.Phase, e.Code, e.Error()
	return turn
}

func (w *workerDispatch) callWorker(quota *WorkerBudget, req runner.TurnRequest, session *string) (runner.TurnResult, error) {
	if _, err := quota.ReserveAttempt(nil); err != nil {
		return runner.TurnResult{}, err
	}
	result, err := w.rounds.workerTurn(req)
	if err == nil {
		return result, nil
	}
	var e *vocab.BbxError
	if !errors.As(err, &e) {
		return runner.NewTurnResult(runner.TurnResult{ExitCode: vocab.TempFailureExitCode, SessionID: session, Reason: "TURN_INTERRUPTED", Detail: err.Error(), StartUnknown: true})
	}
	uncertain := e.Phase != "preflight" && e.Phase != "budget" && e.Phase != "ledger"
	return workerFailure(runner.TurnResult{SessionID: session, StartUnknown: uncertain}, e), nil
}

func continuationReservation(attempt map[string]any, number int) map[string]any {
	if number == 0 {
		return attempt
	}
	budget := maps.Clone(roundObject(attempt["budget"]))
	budget["attempt_id"] = ContextID(roundText(budget["attempt_id"]), number)
	budget["max_attempts"] = 1
	return map[string]any{"budget": budget, "attempt_states": map[string]any{}}
}

func (w *workerDispatch) turn(policy modelpolicy.WorkerContextPolicy, prompt string, session *string, number int, previous *runner.TurnResult) (runner.TurnResult, error) {
	attempt := w.attempt
	reservation := continuationReservation(attempt, number)
	save := func() error {
		if number != 0 {
			maps.Copy(roundObject(attempt["context_attempt_states"]), roundObject(reservation["attempt_states"]))
			attempt["context_rounds"] = number
		}
		return w.save(previous)
	}
	quota, err := NewWorkerBudget(w.repo, reservation, save, w.rounds.workerEvents)
	if err != nil {
		return runner.TurnResult{}, err
	}
	if number == 0 {
		prompt, err = workerPrompt(w.repo, w.state, w.run, w.item, attempt, policy)
		if err != nil {
			return quota.Settle(workerFailure(runner.TurnResult{}, err))
		}
	}
	cwd, err := workerDirectory(w.state)
	if err != nil {
		return quota.Settle(workerFailure(runner.TurnResult{}, err))
	}
	req := runner.NewTurnRequest(context.Background(), cwd, w.repo, prompt)
	req.Sandbox, req.Role = "readonly", "worker"
	req.Model, req.Effort = freezeBudgetField(quota.budget.FrozenModel), roundOption(attempt["effort"])
	instructions := WorkerHarnessInstructions
	req.Instructions, req.OutputSchema = &instructions, runner.WorkerReceiptSchema()
	if previous != nil {
		req.ExpectedPoolInstanceID = freezeBudgetField(previous.PoolInstanceID)
	}
	budget := quota.budget
	budget.FrozenModel, budget.DeadlineTS = freezeBudgetField(budget.FrozenModel), freezeBudgetField(budget.DeadlineTS)
	req.SessionID, req.Budget, req.TimeoutSec = freezeBudgetField(session), &budget, nil
	lease, generation := attempt["lease_id"].(string), attempt["generation"].(int)
	req.LeaseID, req.Generation = freezeBudgetField(&lease), freezeBudgetField(&generation)
	req.ReserveAttempt = func(prior string) (string, error) { return quota.ReserveAttempt(&prior) }
	req.ConfirmStart = quota.ConfirmStart
	var binding *runner.PoolBinding
	req.OnPoolBinding = func(b runner.PoolBinding) error {
		quota.mu.Lock()
		defer quota.mu.Unlock()
		if quota.closed || b.LeaseID != lease || b.Generation != generation || b.ThreadID == nil || *b.ThreadID == "" || b.TurnID == nil || *b.TurnID == "" {
			return vocab.NewError("lease", "LEASE_MISMATCH", roundText(w.item["slice_id"]))
		}
		if err := w.rounds.bindLease(w.repo, b, quota.order[len(quota.order)-1]); err != nil {
			return err
		}
		b.ThreadID, b.TurnID = freezeBudgetField(b.ThreadID), freezeBudgetField(b.TurnID)
		binding = &b
		return nil
	}
	result, err := w.callWorker(quota, req, session)
	if err != nil {
		result = workerFailure(runner.TurnResult{}, err)
	}
	quota.mu.Lock()
	result = checkWorkerBinding(result, binding, number)
	quota.mu.Unlock()
	result, err = quota.Settle(result)
	if number != 0 {
		maps.Copy(roundObject(attempt["context_attempt_states"]), quota.states)
	}
	return result, err
}

func checkWorkerBinding(turn runner.TurnResult, bound *runner.PoolBinding, number int) runner.TurnResult {
	needsContext := turn.WorkerState != nil && *turn.WorkerState == "need_context"
	if !turn.OK || number == 0 && !needsContext {
		return turn
	}
	if bound == nil || turn.SessionID == nil || *turn.SessionID != *bound.ThreadID ||
		turn.PoolInstanceID != nil && *turn.PoolInstanceID != bound.PoolInstanceID ||
		turn.TurnID != nil && *turn.TurnID != *bound.TurnID {
		return runner.TurnResult{ExitCode: vocab.TempFailureExitCode, Phase: "lease", Reason: "POOL_BINDING_MISMATCH", StartUnknown: true}
	}
	if needsContext {
		turn.PoolInstanceID, turn.TurnID = &bound.PoolInstanceID, bound.TurnID
	}
	return turn
}

func (w *workerDispatch) dispatch() runner.TurnResult {
	policy := modelpolicy.GetWorkerContextPolicy()
	session := roundOption(w.attempt["session_id"])
	if reason := roundText(w.attempt["reason"]); reason != "" {
		return workerFailure(runner.TurnResult{}, vocab.NewError("budget", reason, ""))
	}
	var previous *runner.TurnResult
	prompt, total := "", 0
	for number := 0; ; number++ {
		turn, err := w.turn(policy, prompt, session, number, previous)
		if err != nil {
			return workerFailure(turn, err)
		}
		if !turn.OK || !turn.CanReleaseCheckout() {
			return turn
		}
		state := roundText(budgetValue(turn.WorkerState))
		if state != "need_context" {
			if len(turn.Reads) > 0 || len(turn.Edits) > 0 && state != "completed" {
				return workerFailure(turn, vocab.NewError("worker", "INVALID_WORKER_RECEIPT", ""))
			}
			return turn
		}
		if len(turn.Edits) > 0 || len(turn.Reads) == 0 || turn.SessionID == nil || *turn.SessionID == "" {
			return workerFailure(turn, vocab.NewError("worker", "INVALID_WORKER_RECEIPT", ""))
		}
		session = turn.SessionID
		identity := workerIdentity(w.run, w.item, w.attempt)
		if intent := roundText(roundObject(w.attempt["spec"])["intent"]); intent != "" {
			identity = append(identity, contextField("intent", intent))
		}
		prompt, err = SupplementContext(w.repo, w.attempt, turn.Reads, policy, number+1, total, identity)
		if err != nil {
			return workerFailure(turn, err)
		}
		total += len(prompt)
		previous = &turn
	}
}
