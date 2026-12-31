// Package runner defines headless pool turns, stop evidence and public telemetry.
// It never starts a pool or contacts a model.
package runner

const (
	ExecRole        = "exec"
	SandboxReadOnly = "readonly"
	// Exec follows this default. Consult requires read-only access independently.
	DefaultExecSandbox = SandboxReadOnly

	CodexHomeMaxLogDBBytes        = 128 * 1024 * 1024
	JobHostGoTimeoutSec           = 15.0
	RunnerAuthorityProtocol       = 2
	PoolStartupTimeoutSec         = 25.0
	ModelCatalogRetryCooldownSec  = 15.0
	ModelCatalogRefreshTTLSec     = 120.0
	ServiceTierFallbackTTLSec     = 120.0
	MaxConsecutiveCmdFailures     = 4
	MaxConsecutiveApprovalDenials = 3
	DefaultDrainTimeoutSec        = 30.0
)

func ValidToolKinds() []string {
	return []string{"commandExecution", "fileChange", "collabAgentToolCall", "mcpToolCall", "webSearch", "other", "none"}
}
