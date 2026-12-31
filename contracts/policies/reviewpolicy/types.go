// Package reviewpolicy validates review modes, gate limits and report schemas.
package reviewpolicy

type ReviewMode = string
type PreflightAction = string

const MaxPreflightWhitespaceWarnings = 50

func ReviewModes() []string { return []string{"gate_only_skip", "incremental", "trunk_final"} }

type HotspotAdvisoryPolicy struct {
	MaxFileLines, MaxFunctionCC, MaxItems int
}

type GateExecutionPolicy struct {
	IdleTimeoutSec, WallTimeoutSec, QueueTimeoutSec, MaxHostSlots int
}

type ReviewPreflightPolicy struct {
	ProtectViolation, ConflictMarkers, WhitespaceIssues PreflightAction
	HotspotAdvisory                                     HotspotAdvisoryPolicy
	GateExecution                                       GateExecutionPolicy
	FullSuiteGateCommands                               []string
	ForbidRedundantTestsWhenFullSuite                   bool
}

type ReviewModeSpec struct {
	Name                                              ReviewMode
	LLMRequired                                       bool
	DiffScope, ObjectiveBinding                       string
	AutoMultiAgentMinFiles, AutoMultiAgentMinChildren *int
}

type ReviewReportSchemaSpec struct {
	RequiredFields, BlockingSeverities []string
}

type RepairBudget struct {
	WindowRounds, BranchMaxRounds int
}

type ReviewPolicy struct {
	SchemaVersion int
	RepairBudget  RepairBudget
	Preflight     ReviewPreflightPolicy
	Modes         map[string]ReviewModeSpec
	ReportSchema  ReviewReportSchemaSpec
}
