// Package worktree defines OCC's public ports, lease receipts and frozen review facts.
// Under the common Git directory, acquire policy, run, then slice locks.
// Worker calls and verification run outside all three locks.
package worktree

import (
	"errors"
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

const (
	F3MaxParallelSlots      = 4
	DefaultWaitTimeoutSec   = 540.0
	ReviewArchiveDir        = "bbx-reviews"
	ConsultArchiveDir       = "bbx-consults"
	DefaultCoordinator      = snapshot.DefaultCoordinator
	DefaultSliceMaxAttempts = 1
	DirtyPathsLimit         = 20
	VerifyTimeoutSec        = 300
	VerifyOutputTailBytes   = 8192
	StatusRunsLimit         = 20
	StatusGoalPreviewChars  = 160
	StatusSlicePreviewLimit = 20
)

type BranchContract = snapshot.BranchContract
type BranchReviewRecord = snapshot.BranchReviewRecord
type MergedChildRecord = snapshot.MergedChildRecord
type BranchInstanceSnapshot = snapshot.BranchInstanceSnapshot

func BranchCoordinators() []string {
	return snapshot.BranchCoordinators()
}

func AutoHealable(reason string) bool {
	switch reason {
	case "VERIFY_NONZERO_EXIT", "VERIFY_VACUOUS", "CLONE_DIRTY", "NO_COMMITS":
		return true
	}
	return false
}

type VerifyResult struct {
	OK               bool     `json:"ok"`
	ExitCode         int      `json:"exit_code"`
	Command          string   `json:"command"`
	OutputTail       string   `json:"output_tail"`
	Reason           string   `json:"reason"`
	Vacuous          bool     `json:"vacuous"`
	MatchedRepoPaths []string `json:"matched_repo_paths"`
	SetupMS          int      `json:"setup_ms"`
	ExecMS           int      `json:"exec_ms"`
	PostcheckMS      int      `json:"postcheck_ms"`
	QueueWaitMS      int      `json:"queue_wait_ms"`
}

func (r VerifyResult) Validate() error {
	if min(r.SetupMS, r.ExecMS, r.PostcheckMS, r.QueueWaitMS) < 0 {
		return errors.New("Invalid verification result")
	}
	return nil
}

type SliceScope struct {
	Allowed   []string `json:"allowed"`
	Protected []string `json:"protected"`
}

type SliceSpec struct {
	Intent        string                 `json:"intent"`
	VerifyCmd     string                 `json:"verify_cmd"`
	Scope         SliceScope             `json:"scope"`
	ContextRefs   []string               `json:"context_refs"`
	Effort        *string                `json:"effort"`
	AgySessionDir *string                `json:"agy_session_dir"`
	Plan          *string                `json:"plan"`
	PriorReview   *string                `json:"prior_review"`
	Goal          string                 `json:"goal"`
	Edits         []batchedits.BatchEdit `json:"edits"`
}

func (s SliceSpec) Validate() error {
	return batchedits.ValidateBatchEdits(s.Edits)
}

func SliceSpecFields() []string {
	t := reflect.TypeFor[SliceSpec]()
	keys := make([]string, t.NumField())
	for i := range keys {
		keys[i] = t.Field(i).Tag.Get("json")
	}
	return keys
}

type MergeTiming struct {
	ChildGateMS      int `json:"child_gate_ms"`
	MergeConstructMS int `json:"merge_construct_ms"`
	CASCheckoutMS    int `json:"cas_checkout_ms"`
}

type MergeReceipt struct {
	TargetRef            vocab.BranchRef              `json:"target_ref"`
	InstanceID           string                       `json:"instance_id"`
	MainBefore           vocab.CommitOID              `json:"main_before"`
	MainAfter            vocab.CommitOID              `json:"main_after"`
	VerifiedSHA          vocab.CommitOID              `json:"verified_sha"`
	RunIDs               []string                     `json:"run_ids"`
	SliceDispositions    map[string]map[string]string `json:"slice_dispositions"`
	DestRef              vocab.BranchRef              `json:"dest_ref"`
	MergeRecord          string                       `json:"merge_record"`
	ParentInstanceID     *string                      `json:"parent_instance_id"`
	MergedChild          *MergedChildRecord           `json:"merged_child"`
	Timing               *MergeTiming                 `json:"timing"`
	DelegationID         *string                      `json:"delegation_id"`
	DelegationGeneration *int                         `json:"delegation_generation"`
	Takeover             *bool                        `json:"takeover"`
	HotspotAdvisories    []string                     `json:"hotspot_advisories"`
}

func copyValue[T any](v *T) *T {
	if v == nil {
		return nil
	}
	c := *v
	return &c
}

func copyChild(child MergedChildRecord) MergedChildRecord {
	child.ChangedFiles = slices.Clone(child.ChangedFiles)
	child.MergeParents = slices.Clone(child.MergeParents)
	return child
}

// Frozen detaches the mutable run and slice data before crossing the port.
func (r MergeReceipt) Frozen() MergeReceipt {
	r.ParentInstanceID = copyValue(r.ParentInstanceID)
	r.DelegationID = copyValue(r.DelegationID)
	r.DelegationGeneration = copyValue(r.DelegationGeneration)
	r.Takeover = copyValue(r.Takeover)
	r.Timing = copyValue(r.Timing)
	if r.MergedChild != nil {
		child := copyChild(*r.MergedChild)
		r.MergedChild = &child
	}
	r.RunIDs = slices.Clone(r.RunIDs)
	r.SliceDispositions = maps.Clone(r.SliceDispositions)
	for run, dispositions := range r.SliceDispositions {
		r.SliceDispositions[run] = maps.Clone(dispositions)
	}
	r.HotspotAdvisories = slices.Clone(r.HotspotAdvisories)
	return r
}

type MergeConfirmation struct {
	Repo              string          `json:"repo"`
	Branch            string          `json:"branch"`
	InstanceID        string          `json:"instance_id"`
	ContractVersion   int             `json:"contract_version"`
	BaseSHA           vocab.CommitOID `json:"base_sha"`
	VerifiedSHA       vocab.CommitOID `json:"verified_sha"`
	DiffStat          string          `json:"diff_stat"`
	Cleanup           bool            `json:"cleanup"`
	HotspotAdvisories []string        `json:"hotspot_advisories"`
}

type ReviewDiffCheck struct {
	ConflictMarkers    []string `json:"conflict_markers"`
	WhitespaceWarnings []string `json:"whitespace_warnings"`
}

type BranchReviewSnapshot struct {
	Branch                   string               `json:"branch"`
	TargetRef                vocab.BranchRef      `json:"target_ref"`
	ChildWT                  string               `json:"child_wt"`
	SandboxCWD               string               `json:"sandbox_cwd"`
	InstanceID               string               `json:"instance_id"`
	ContractVersion          int                  `json:"contract_version"`
	Contract                 BranchContract       `json:"contract"`
	HeadSHA                  vocab.CommitOID      `json:"head_sha"`
	MainBaseSHA              vocab.CommitOID      `json:"main_base_sha"`
	DiffStat                 string               `json:"diff_stat"`
	PriorReview              *string              `json:"prior_review"`
	BaseRefreshOnly          bool                 `json:"base_refresh_only"`
	BaseRef                  vocab.BranchRef      `json:"base_ref"`
	ChangedFiles             []string             `json:"changed_files"`
	DiffCheck                ReviewDiffCheck      `json:"diff_check"`
	PriorReviewedSHA         *vocab.CommitOID     `json:"prior_reviewed_sha"`
	IncrementalChangedFiles  []string             `json:"incremental_changed_files"`
	IncrementalAncestorValid bool                 `json:"incremental_ancestor_valid"`
	ZeroOverlapSyncProven    bool                 `json:"zero_overlap_sync_proven"`
	Reviews                  []BranchReviewRecord `json:"reviews"`
	HasDirectBranchRuns      bool                 `json:"has_direct_branch_runs"`
	MergedChildren           []MergedChildRecord  `json:"merged_children"`
	MergedChildrenChainValid bool                 `json:"merged_children_chain_valid"`
	TrunkDirectCommitFiles   []string             `json:"trunk_direct_commit_files"`
	PlanSHA256               *string              `json:"plan_sha256"`
	MergeBaseSHA             *vocab.CommitOID     `json:"merge_base_sha"`
	PriorMergeBaseSHA        *vocab.CommitOID     `json:"prior_merge_base_sha"`
	PriorCoveredLandings     []vocab.CommitOID    `json:"prior_covered_landings"`
	BaseSources              map[string]string    `json:"base_sources"`
	StartedAt                string               `json:"started_at"`
}

func (r BranchReviewSnapshot) Frozen() BranchReviewSnapshot {
	r.PriorReview = copyValue(r.PriorReview)
	r.PriorReviewedSHA = copyValue(r.PriorReviewedSHA)
	r.PlanSHA256 = copyValue(r.PlanSHA256)
	r.MergeBaseSHA = copyValue(r.MergeBaseSHA)
	r.PriorMergeBaseSHA = copyValue(r.PriorMergeBaseSHA)
	r.BaseSources = maps.Clone(r.BaseSources)
	r.ChangedFiles = slices.Clone(r.ChangedFiles)
	r.DiffCheck.ConflictMarkers = slices.Clone(r.DiffCheck.ConflictMarkers)
	r.DiffCheck.WhitespaceWarnings = slices.Clone(r.DiffCheck.WhitespaceWarnings)
	r.IncrementalChangedFiles = slices.Clone(r.IncrementalChangedFiles)
	r.TrunkDirectCommitFiles = slices.Clone(r.TrunkDirectCommitFiles)
	r.PriorCoveredLandings = slices.Clone(r.PriorCoveredLandings)
	r.Reviews = slices.Clone(r.Reviews)
	for i := range r.Reviews {
		review := &r.Reviews[i]
		review.PlanSHA256 = copyValue(review.PlanSHA256)
		review.PriorReviewedSHA = copyValue(review.PriorReviewedSHA)
		review.ReviewMode = copyValue(review.ReviewMode)
	}
	r.MergedChildren = slices.Clone(r.MergedChildren)
	for i, child := range r.MergedChildren {
		r.MergedChildren[i] = copyChild(child)
	}
	r.Contract.Plan = copyValue(r.Contract.Plan)
	r.Contract.AgySessionDir = copyValue(r.Contract.AgySessionDir)
	r.Contract.FrozenModel = copyValue(r.Contract.FrozenModel)
	r.Contract.MaxEffort = copyValue(r.Contract.MaxEffort)
	r.Contract.MaxAttempts = copyValue(r.Contract.MaxAttempts)
	r.Contract.MaxParallel = copyValue(r.Contract.MaxParallel)
	r.Contract.DeadlineTS = copyValue(r.Contract.DeadlineTS)
	r.Contract.DelegationID = copyValue(r.Contract.DelegationID)
	r.Contract.Protect = slices.Clone(r.Contract.Protect)
	r.Contract.AllowedScope = slices.Clone(r.Contract.AllowedScope)
	return r
}
