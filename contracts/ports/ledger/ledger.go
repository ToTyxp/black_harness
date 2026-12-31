// Package ledger defines the handoff to the append-only fact ledger.
// Projection, validation of events, and filesystem access belong to the box.
package ledger

import (
	"slices"

	"bbx-go/vocab"
)

const (
	DefaultSummaryLimit = 50
	NoAnomaly           = "NONE"
)

// Each accessor returns its own copy of the original frozen allowlist.
func ValidProviders() []string { return []string{"agy", "codex"} }

func ValidComponents() []string {
	return []string{"bbx_cli", "codex_runner", "other", "runtime_hook", "security_guard", "worktree_occ"}
}

func ValidActions() []string {
	return []string{
		"abort", "agy_response", "budget_rejected", "cli_rejected",
		"delegate_abort", "delegate_escalate", "delegate_open", "delegate_shrink", "delegate_takeover",
		"land_batch", "merge_branch", "merge_main", "other_tool", "post_tool_bbx",
		"pre_tool_ask", "pre_tool_deny", "pre_tool_force_ask", "probe", "run_batch",
		"stop_check", "submit", "turn_complete", "turn_failed", "turn_preflight",
		"verify_failed", "wait", "work",
	}
}

func ValidAnomalyTypes() []string {
	return []string{
		"BUDGET_REJECTED", "GIT_FENCE_DENY", "HOOK_FAIL_CLOSED", "LEASE_INDEX_WARNING",
		"LEDGER_WRITE_FAILED", "MERGE_CONFLICT_OR_DRIFT", NoAnomaly, "POOL_UNAVAILABLE",
		"PROXY_PREFLIGHT_FAIL", "SUBAGENT_GUARD_DENY", "TOOL_EXEC_ERROR", "TURN_EXEC_ERROR",
		"TURN_LOOP_BREAKER", "TURN_TIMEOUT", "VERIFY_CMD_FAILED",
	}
}

func IsValidProvider(v string) bool    { return slices.Contains(ValidProviders(), v) }
func IsValidComponent(v string) bool   { return slices.Contains(ValidComponents(), v) }
func IsValidAction(v string) bool      { return slices.Contains(ValidActions(), v) }
func IsValidAnomalyType(v string) bool { return slices.Contains(ValidAnomalyTypes(), v) }

type FactEventInput struct {
	Component        string         `json:"component"`
	Action           string         `json:"action"`
	ExitCode         int            `json:"exit_code"`
	IsAnomaly        bool           `json:"is_anomaly"`
	AnomalyType      string         `json:"anomaly_type"`
	Workspace        string         `json:"workspace"`
	Repo             string         `json:"repo"`
	ConversationID   string         `json:"conversation_id"`
	TranscriptPath   string         `json:"transcript_path"`
	RawDiag          string         `json:"raw_diag"`
	DurationMS       int            `json:"duration_ms"`
	Metrics          map[string]any `json:"metrics"`
	PreflightEventID *string        `json:"preflight_event_id"`
	MergeTelemetry   map[string]any `json:"merge_telemetry"`
	IdempotencyKey   *string        `json:"idempotency_key"`
	CorrelationID    *string        `json:"correlation_id"`
	Provider         *string        `json:"provider"`
}

func NewFactEventInput(component, action string, exitCode int) FactEventInput {
	return FactEventInput{Component: component, Action: action, ExitCode: exitCode, AnomalyType: NoAnomaly}
}

type LedgerStatsSummary struct {
	TotalEvents     int              `json:"total_events"`
	AnomalyCount    int              `json:"anomaly_count"`
	RecentAnomalies []map[string]any `json:"recent_anomalies"`
	AvgTokPerSec    *float64         `json:"avg_tok_per_sec"`
	CacheHitRate    *float64         `json:"cache_hit_rate"`
}

func NewLedgerStatsSummary(totalEvents, anomalyCount int) LedgerStatsSummary {
	return LedgerStatsSummary{TotalEvents: totalEvents, AnomalyCount: anomalyCount, RecentAnomalies: []map[string]any{}}
}

type FactLedgerPort interface {
	AppendEvent(event FactEventInput) (vocab.EventID, error)
	// AppendEvents applies idempotency under one lock and returns IDs in input order.
	AppendEvents(events []FactEventInput) ([]vocab.EventID, error)
	HasPreflightEvent(preflightEventID string) (bool, error)
	SummarizeRecent(workspace string, limit int) (LedgerStatsSummary, error)
}
