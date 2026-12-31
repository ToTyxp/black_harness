package worktree_occ

import (
	"errors"
	"maps"
	"slices"
	"sync"
	"time"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

var _ worktree.WorkerBudgetPort = (*WorkerBudget)(nil)

// WorkerBudget issues the attempt ID only after saving the authorization.
// Save performs one short transaction and must not re-enter the budget.
type WorkerBudget struct {
	mu                         sync.Mutex
	repo                       string
	budget                     runner.BudgetEnvelope
	states                     map[string]any
	order                      []string
	preflightReserved          bool
	save                       func() error
	events                     *worktree.WorkerEvents
	started                    time.Time
	failure                    *vocab.BbxError
	confirmationFailed, closed bool
}

func NewWorkerBudget(repo string, attempt map[string]any, save func() error, events *worktree.WorkerEvents) (*WorkerBudget, error) {
	var budget runner.BudgetEnvelope
	if err := DecodeRecord(attempt["budget"].(map[string]any), &budget); err != nil {
		return nil, err
	}
	order, err := Authorizations(attempt)
	if err != nil {
		return nil, err
	}
	states := attempt["attempt_states"].(map[string]any)
	return &WorkerBudget{repo: repo, budget: budget, states: states, order: order[:len(states)], preflightReserved: attempt["preflight_reserved"] == true, save: save, events: events, started: time.Now()}, nil
}

func (q *WorkerBudget) acceptsPrevious(previous *string) bool {
	if len(q.order) == 0 {
		return previous == nil
	}
	return previous != nil && *previous == q.order[len(q.order)-1]
}

func (q *WorkerBudget) ReserveAttempt(previous *string) (string, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.closed || q.failure != nil || !q.acceptsPrevious(previous) || q.budget.MaxAttempts.Compare(vocab.IntegerOf(len(q.order))) <= 0 {
		return "", vocab.NewError("budget", "BUDGET_REJECTED", "")
	}
	key, err := runner.NextAttemptID(q.budget.AttemptID, len(q.order))
	if err != nil {
		return "", err
	}
	if previous != nil {
		q.states[*previous] = "started"
	}
	if previous != nil || !q.preflightReserved {
		if err := Preflight(q.events, q.repo, key); err != nil {
			q.failure = err.(*vocab.BbxError)
			return "", err
		}
	}
	q.states[key] = "authorized"
	q.order = append(q.order, key)
	if err := q.save(); err != nil {
		q.failure = vocab.NewError("budget", "BUDGET_WRITE_FAILED", "")
		// The rename may have succeeded before the directory sync failed.
		// Revoke the ID on disk because it never reached the runner.
		q.states[key] = "unused"
		rollback := q.save()
		return "", errors.Join(q.failure, err, rollback)
	}
	return key, nil
}

func (q *WorkerBudget) ConfirmStart(key string) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.closed || q.states[key] != "authorized" {
		return errors.New("Unexpected worker start confirmation")
	}
	q.states[key] = "started"
	if err := q.save(); err != nil {
		q.failure = vocab.NewError("budget", "BUDGET_WRITE_FAILED", "")
		q.confirmationFailed = true
		return errors.Join(q.failure, err)
	}
	return nil
}

func authorizationOutcome(turn runner.TurnResult, key string) string {
	started, ok := turn.Metrics["turn_started"].(bool)
	if !ok {
		started = turn.OK || worktree.AutoHealable(turn.Reason)
	}
	if started || slices.Contains(turn.StartedAttemptIDs, key) {
		return "started"
	}
	if turn.StartUnknown || turn.StopUnconfirmed {
		return "unknown"
	}
	return "unused"
}

// Only synthetic failures need a fresh turn. Forward a worker's actual
// receipt unchanged, including any explicitly supplied phase.
func finishSyntheticFailure(events *worktree.WorkerEvents, repo, reason string, started float64, key *string) error {
	turn, err := runner.NewTurnResult(runner.TurnResult{ExitCode: 1, Reason: reason})
	if err == nil {
		_, err = events.Finish(repo, turn, started, key)
	}
	return err
}

func (q *WorkerBudget) Settle(turn runner.TurnResult) (runner.TurnResult, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.closed = true
	if q.failure != nil {
		turn.OK = false
		turn.ExitCode = 1
		turn.Reason = q.failure.Code
		turn.Phase = q.failure.Phase
		turn.StartUnknown = turn.StartUnknown || q.confirmationFailed
	}
	started, unknown := []string{}, []string{}
	for _, key := range q.order {
		if q.states[key] == "authorized" {
			q.states[key] = authorizationOutcome(turn, key)
		}
		switch q.states[key] {
		case "started":
			started = append(started, key)
		case "unknown":
			unknown = append(unknown, key)
		}
	}
	metrics := make(map[string]any)
	maps.Copy(metrics, turn.Metrics)
	metrics["authorized_attempt_ids"] = slices.Clone(q.order)
	metrics["started_attempt_ids"] = started
	metrics["unknown_attempt_ids"] = unknown
	turn.Metrics = metrics
	if q.events != nil && (len(q.order) > 0 || q.preflightReserved) {
		key := q.budget.AttemptID
		// Hand off start time in Unix seconds, accounting for wall-clock
		// adjustments with the monotonic component of the measured interval.
		start := float64(time.Now().UnixNano())/1e9 - time.Since(q.started).Seconds()
		for i, id := range q.order {
			key = id
			if i+1 < len(q.order) {
				if err := finishSyntheticFailure(q.events, q.repo, "tier_retry", start, &id); err != nil {
					return turn, err
				}
			}
		}
		event, err := q.events.Finish(q.repo, turn, start, &key)
		if err != nil {
			return turn, err
		}
		if (turn.PreflightEventID == nil || *turn.PreflightEventID == "") && event != "" {
			turn.PreflightEventID = &event
		}
	}
	return turn, nil
}
