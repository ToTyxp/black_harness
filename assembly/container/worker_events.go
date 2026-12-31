package container

import (
	"cmp"
	"maps"
	"strings"
	"time"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
)

func turnAnomalyType(turn runner.TurnResult) string {
	switch {
	case turn.Reason == "LEDGER_WRITE_FAILED":
		return "LEDGER_WRITE_FAILED"
	case turn.OK || turn.Reason == "turn_cancelled":
		return ledger.NoAnomaly
	case turn.Reason == "turn_timeout":
		return "TURN_TIMEOUT"
	case turn.Reason == "turn_loop_breaker":
		return "TURN_LOOP_BREAKER"
	case strings.Contains(strings.ToLower(turn.Reason), "proxy"):
		return "PROXY_PREFLIGHT_FAIL"
	default:
		return "TURN_EXEC_ERROR"
	}
}

func turnBudgetRejected(reason string) bool {
	return reason == "budget_rejected" || reason == "BUDGET_PARALLEL_EXCEEDED"
}

func eventIdentity(id *string) *string {
	if id == nil {
		return nil
	}
	value := *id
	return &value
}

func codexEvent(repo, action string, exit int) ledger.FactEventInput {
	provider := "codex"
	event := ledger.NewFactEventInput("codex_runner", action, exit)
	event.Repo, event.Workspace, event.Provider = repo, repo, &provider
	return event
}

// RecordCodexTurnEvent accepts the invocation's branch explicitly. The
// elapsed time covers only the turn that supplied the metrics.
func RecordCodexTurnEvent(log ledger.FactLedgerPort, repo string, turn runner.TurnResult, started time.Time, attemptID *string, branch string) string {
	duration := int(time.Since(started).Milliseconds())
	anomaly := turnAnomalyType(turn)
	action := "turn_failed"
	if turnBudgetRejected(turn.Reason) {
		action, anomaly = "budget_rejected", "BUDGET_REJECTED"
	} else if turn.OK {
		action = "turn_complete"
	}
	event := codexEvent(repo, action, turn.ExitCode)
	event.IsAnomaly, event.AnomalyType = anomaly != ledger.NoAnomaly, anomaly
	event.DurationMS = duration
	event.RawDiag = cmp.Or(turn.Detail, turn.Reason)
	event.CorrelationID = eventIdentity(attemptID)
	if attemptID != nil && *attemptID != "" {
		key := *attemptID + ":finish"
		event.IdempotencyKey = &key
	}
	event.PreflightEventID = eventIdentity(turn.PreflightEventID)
	event.Metrics = map[string]any{}
	maps.Copy(event.Metrics, turn.Metrics)
	if turn.SessionID != nil && *turn.SessionID != "" {
		event.Metrics["session_id"] = *turn.SessionID
	}
	if branch != "" {
		event.Metrics["branch"] = branch
	}
	id, _ := SafeAppendEvent(log, event)
	return id
}

// NewWorkerEvents binds ledger capabilities to the worker protocol. Reservation
// failures propagate before work starts. Finish and audit are diagnostic writes.
func NewWorkerEvents(log ledger.FactLedgerPort) worktree.WorkerEvents {
	return worktree.WorkerEvents{
		Preflight: func(repo, attemptID string) (string, error) {
			event := codexEvent(repo, "turn_preflight", 0)
			key := attemptID + ":reserve"
			event.IdempotencyKey, event.CorrelationID = &key, &attemptID
			return SafeAppendEvent(log, event)
		},
		Finish: func(repo string, turn runner.TurnResult, started float64, attemptID *string) (string, error) {
			// The OCC port transports the estimated start instant in Unix seconds.
			start := time.Unix(0, int64(started*float64(time.Second)))
			return RecordCodexTurnEvent(log, repo, turn, start, attemptID, ""), nil
		},
		Audit: func(repo string, result map[string]any) error {
			RecordWorkerAudit(log, repo, result)
			return nil
		},
	}
}
