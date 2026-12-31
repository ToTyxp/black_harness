package worktree

import (
	"encoding/json"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type WorkerTurnCallable func(runner.TurnRequest) (runner.TurnResult, error)
type GitFenceCallable func(repo string) error
type StopConfirmCallable func(binding map[string]any) (runner.StopConfirmation, error)

// OCC owns each reservation until confirmed, released or charged as unknown.
type WorkerBudgetPort interface {
	ReserveAttempt(previous *string) (string, error)
	ConfirmStart(attemptID string) error
	Settle(turn runner.TurnResult) (runner.TurnResult, error)
}

type WorkerEvents struct {
	Preflight func(string, string) (string, error)
	Finish    func(string, runner.TurnResult, float64, *string) (string, error)
	Audit     func(string, map[string]any) error
}

type CowHandle struct {
	Checkout    string
	MarkStopped func() error
}

type BranchConfigureOptions struct {
	Reset         bool
	BaseSpecified *bool
	Coordinator   *string
}

type CommitBranchReviewOptions struct {
	Out                     *string
	AgySessionDir           *string
	ValidateOutput          func(path string, writing bool) error
	GateOnlyRefresh         bool
	FrozenObjectiveReviewed bool
	PlanSHA256              *string
	PriorReviewedSHA        *vocab.CommitOID
	ReviewMode              *string
	PreflightGateMS         *int
	ReviewLLMMS             *int
}

type BatchInitOptions struct {
	Branch string
	Goal   string
	Slices []map[string]any
	RunID  *string
}

type RunSliceOptions struct {
	Model        *string
	Effort       *string
	AutoStage    bool
	ContinueTurn bool
	Note         string
	Findings     *string
	ExpectRound  *json.Number // Canonical nonnegative decimal, nil when omitted.
	MaxAttempts  *vocab.Integer
	FreshSession bool
	RebaseTarget bool
}

type ReverifySliceOptions struct {
	AutoStage   bool
	ExpectRound *json.Number // Same expectation as RunSliceOptions.
	Note        string
}

type StatusOptions struct {
	RunID          *string
	SliceID        *string
	Branch         *string
	IncludeHistory *bool
}

type SlicePatch = guard.SlicePatch

type OpenDelegationOptions struct {
	Branch      string
	DeputyID    string
	Allow       []string
	Goal        string
	Gate        string
	ReadPins    []string
	Protect     []string
	MaxAttempts *vocab.Integer
	MaxParallel *vocab.Integer
	DeadlineTS  *float64
	MaxEffort   *string
}

type SubmitOptions struct {
	Branch           string
	RequestID        string
	Slices           []map[string]any
	RunID            *string
	Model            *string
	Effort           *string
	MaxAttempts      *vocab.Integer
	DefaultVerifyCmd *string
	AgySessionDir    *string
}

type WaitAnyOptions struct {
	Branch     string
	LeaseIDs   []string
	TimeoutSec *float64
}

type AbortLeaseOptions struct {
	Branch         string
	LeaseID        string
	Reason         string
	ConfirmStopped StopConfirmCallable
}

// WorktreeOccPort owns recoverable runs, merges, leases and temporary checkouts.
// Callers must invoke the release function returned by each successful OpenBranchReview
// or CreateCowSandbox. A sandbox must also be marked stopped once all writers exit.
type WorktreeOccPort interface {
	CheckBudget(contract BranchContract, model, effort *string, attempts vocab.Integer) error
	BranchConfigure(repo, branch string, contract BranchContract, options BranchConfigureOptions) (BranchInstanceSnapshot, error)
	ActiveBranch(repo, branch string) (BranchInstanceSnapshot, error)
	VerifiedDelivery(repo string, snapshot BranchInstanceSnapshot, verifiedSHA string) (*BranchReviewRecord, error)
	OpenBranchReview(repo, branch string) (BranchReviewSnapshot, func() error, error)
	VerifyCheckout(checkout, command string, gatePolicy *reviewpolicy.GateExecutionPolicy) (VerifyResult, error)
	CommitBranchReview(repo string, review BranchReviewSnapshot, report map[string]any, options CommitBranchReviewOptions) (BranchReviewRecord, error)
	BatchInit(repo string, options BatchInitOptions) (map[string]any, error)
	RunSlice(repo, runID, sliceID string, options RunSliceOptions) (map[string]any, error)
	ReverifySlice(repo, runID, sliceID string, options ReverifySliceOptions) (map[string]any, error)
	UpdateSpec(repo, runID, sliceID string, patch map[string]any) (map[string]any, error)
	RecastSlice(repo, runID, sliceID, reason string) (map[string]any, error)
	LandBatch(repo, runID string, handoff bool) (map[string]any, error)
	MergeMain(repo, branch, verifiedSHA string, cleanup bool, confirm func(MergeConfirmation) (bool, error)) (MergeReceipt, error)
	MergeBranch(repo, branch, verifiedSHA string, cleanup bool) (MergeReceipt, error)
	Status(repo string, options StatusOptions) (map[string]any, error)
	ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error)
	RunMatchesBranch(repo, runID, branch string, requiredProtect []string, slicePatch *SlicePatch) (bool, error)
	GC(repo string, apply bool, instanceIDs []string) (map[string]any, error)
	CreateCowSandbox(repo string) (CowHandle, func() error, error)
	OpenDelegation(repo string, options OpenDelegationOptions) (map[string]any, error)
	ShrinkDelegation(repo, branch string, allow []string) (map[string]any, error)
	EscalateDelegation(repo, branch, reason string, confirmStopped StopConfirmCallable) (map[string]any, error)
	TakeoverDelegation(repo, branch, draftSHA string) (map[string]any, error)
	AbortDelegation(repo, branch, reason string, confirmStopped StopConfirmCallable) (map[string]any, error)
	ListDelegations(repo, branch string) ([]DelegationLease, error)
	Submit(repo string, options SubmitOptions) (SubmitResult, error)
	WaitAny(repo string, options WaitAnyOptions) (map[string]any, error)
	AbortLease(repo string, options AbortLeaseOptions) (map[string]any, error)
	OpenLeases(repo, branch string) ([]ScopeLease, error)
	HandoffCamp(repo string, receipt SubmitResult, jobPID *int, failure *string) error
	RunCamp(repo string, receipt SubmitResult) error
	RunJob(repo, leaseID string, generation int) (map[string]any, error)
	WorkerRequestID(request runner.TurnRequest) (string, error)
}
