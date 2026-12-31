package runner

import (
	"context"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

type ApprovalHandler func(guard.RPCApprovalRequest) (guard.RPCApprovalDecision, error)
type SeatbeltDenyLookup func(*string) (map[string]struct{}, error)
type TurnSandboxResolver func(guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error)
type CancelCheck func() bool

type cancelKey struct{}

// WithTurnCancelCheck scopes the default check to a caller's request context.
func WithTurnCancelCheck(ctx context.Context, check CancelCheck) context.Context {
	return context.WithValue(ctx, cancelKey{}, check)
}

type BudgetEnvelope struct {
	FrozenModel *string       `json:"frozen_model"`
	MaxEffort   string        `json:"max_effort"`
	MaxAttempts vocab.Integer `json:"max_attempts"`
	MaxParallel int           `json:"max_parallel"`
	DeadlineTS  *float64      `json:"deadline_ts"`
	AttemptID   string        `json:"attempt_id"`
}

func NewBudgetEnvelope() BudgetEnvelope {
	return BudgetEnvelope{MaxEffort: modelpolicy.AutoEscalateMaxEffort(), MaxAttempts: vocab.IntegerOf(1), MaxParallel: 1}
}

type TurnRequest struct {
	CWD                    string                  `json:"cwd"`
	Repo                   string                  `json:"repo"`
	Prompt                 string                  `json:"prompt"`
	Sandbox                guardpolicy.SandboxMode `json:"sandbox"`
	Role                   guardpolicy.TurnRole    `json:"role"`
	Model                  *string                 `json:"model"`
	Effort                 *string                 `json:"effort"`
	Instructions           *string                 `json:"instructions"`
	OutputSchema           map[string]any          `json:"output_schema"`
	SessionID              *string                 `json:"session_id"`
	MultiAgent             bool                    `json:"multi_agent"`
	TimeoutSec             *float64                `json:"timeout_sec"`
	CancelCheck            CancelCheck             `json:"-"`
	ServiceTier            *string                 `json:"service_tier"`
	Budget                 *BudgetEnvelope         `json:"budget"`
	LeaseID                *string                 `json:"lease_id"`
	Generation             *int                    `json:"generation"`
	ExpectedPoolInstanceID *string                 `json:"expected_pool_instance_id"`
	// Each started retry must exchange the previous ID for a fresh reservation.
	ReserveAttempt func(string) (string, error) `json:"-"`
	ConfirmStart   func(string) error           `json:"-"`
	// Publish stop identity before confirming the budget charge.
	OnPoolBinding func(PoolBinding) error `json:"-"`
}

func NewTurnRequest(ctx context.Context, cwd, repo, prompt string) TurnRequest {
	cancel, _ := ctx.Value(cancelKey{}).(CancelCheck)
	return TurnRequest{CWD: cwd, Repo: repo, Prompt: prompt, Sandbox: DefaultExecSandbox, Role: ExecRole, CancelCheck: cancel}
}

type TurnResult struct {
	OK                bool                     `json:"ok"`
	ExitCode          int                      `json:"exit_code"`
	SessionID         *string                  `json:"session_id"`
	WorkerState       *string                  `json:"worker_state"`
	Summary           string                   `json:"summary"`
	Assumptions       []string                 `json:"assumptions"`
	Edits             []batchedits.BatchEdit   `json:"edits"`
	Reads             []batchedits.ContextRead `json:"reads"`
	RawText           string                   `json:"raw_text"`
	Phase             string                   `json:"phase"`
	Reason            string                   `json:"reason"`
	Detail            string                   `json:"detail"`
	CanRetrySalvage   bool                     `json:"can_retry_salvage"`
	Metrics           map[string]any           `json:"metrics"`
	PreflightEventID  *string                  `json:"preflight_event_id"`
	StartedAttemptIDs []string                 `json:"started_attempt_ids"`
	StartUnknown      bool                     `json:"start_unknown"`
	PoolInstanceID    *string                  `json:"pool_instance_id"`
	TurnID            *string                  `json:"turn_id"`
	PoolExited        bool                     `json:"pool_exited"`
	StopUnconfirmed   bool                     `json:"stop_unconfirmed"`
}

func NewTurnResult(result TurnResult) (TurnResult, error) {
	if err := batchedits.ValidateBatchEdits(result.Edits); err != nil {
		return TurnResult{}, err
	}
	if result.Phase == "" {
		result.Phase = "turn"
	}
	if result.Assumptions == nil {
		result.Assumptions = []string{}
	}
	if result.Edits == nil {
		result.Edits = []batchedits.BatchEdit{}
	}
	if result.Reads == nil {
		result.Reads = []batchedits.ContextRead{}
	}
	if result.Metrics == nil {
		result.Metrics = map[string]any{}
	}
	if result.StartedAttemptIDs == nil {
		result.StartedAttemptIDs = []string{}
	}
	if result.StopUnconfirmed {
		result.CanRetrySalvage = false
	}
	return result, nil
}

func (r TurnResult) CanReleaseCheckout() bool {
	return !r.StopUnconfirmed && !r.PoolExited && !r.StartUnknown
}

// CodexRunnerPort owns turn execution, live observations and stop evidence.
type CodexRunnerPort interface {
	RunTurn(req TurnRequest, requestID *string) (TurnResult, error)
	ReadPoolLiveStatus() (PoolLiveSnapshot, error)
	Probe() (ProbeSnapshot, error)
	// A nil result means all sandboxes must be retained.
	ActiveCOWPaths() ([]string, error)
	GC(apply bool) (map[string]any, error)
	DrainPool(timeoutSec float64) (bool, error)
	DrainUnderLaunchLock(swap func() error, timeoutSec float64) error
	ConfirmTurnStopped(binding PoolBinding) (StopConfirmation, error)
	RecordedStop(identity AttemptIdentity, pool, thread, turn *string) (StopConfirmation, error)
	InterruptTurn(poolInstanceID *string, leaseID string, generation int, threadID, turnID, requestID, attemptID *string, allowUnstartedFence bool) (StopConfirmation, error)
	FenceOfflineUnstarted(identity AttemptIdentity) (StopConfirmation, error)
}
