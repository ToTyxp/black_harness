// Package snapshot holds the branch facts shared by the guard and OCC ports.
// It has no dependency on either implementation or on the worker runtime.
package snapshot

import "bbx-go/vocab"

const DefaultCoordinator = "agy"

func BranchCoordinators() []string {
	return []string{DefaultCoordinator, "codex"}
}

type BranchContract struct {
	Protect         []string       `json:"protect"`
	Plan            *string        `json:"plan"`
	Goal            string         `json:"goal"`
	Gate            string         `json:"gate"`
	AgySessionDir   *string        `json:"agy_session_dir"`
	BaseRef         string         `json:"base_ref"`
	FrozenModel     *string        `json:"frozen_model"`
	MaxEffort       *string        `json:"max_effort"`
	MaxAttempts     *vocab.Integer `json:"max_attempts"`
	MaxParallel     *vocab.Integer `json:"max_parallel"`
	DeadlineTS      *float64       `json:"deadline_ts"`
	DelegationID    *string        `json:"delegation_id"`
	DelegationDepth int            `json:"delegation_depth"`
	AllowedScope    []string       `json:"allowed_scope"`
}

func DefaultBranchContract() BranchContract {
	return BranchContract{BaseRef: vocab.MainRef, Protect: []string{}, AllowedScope: []string{}}
}

func hasText(s *string) bool {
	return s != nil && *s != ""
}

// Configured ignores the base reference. Explicit numeric limits count even at zero.
func (c BranchContract) Configured() bool {
	return hasText(c.Plan) || c.Goal != "" || c.Gate != "" || len(c.Protect) > 0 ||
		hasText(c.AgySessionDir) || hasText(c.FrozenModel) || hasText(c.MaxEffort) ||
		c.MaxAttempts != nil || c.MaxParallel != nil || c.DeadlineTS != nil ||
		hasText(c.DelegationID) || c.DelegationDepth != 0 || len(c.AllowedScope) > 0
}

type BranchReviewRecord struct {
	Round                   int              `json:"round"`
	ContractVersion         int              `json:"contract_version"`
	ReviewedSHA             vocab.CommitOID  `json:"reviewed_sha"`
	MainBaseSHA             vocab.CommitOID  `json:"main_base_sha"`
	DiffStat                string           `json:"diff_stat"`
	OutPath                 string           `json:"out_path"`
	Verdict                 string           `json:"verdict"`
	IntentAligned           bool             `json:"intent_aligned"`
	BaseRefreshOnly         bool             `json:"base_refresh_only"`
	GateOnlyRefresh         bool             `json:"gate_only_refresh"`
	FrozenObjectiveReviewed bool             `json:"frozen_objective_reviewed"`
	PlanSHA256              *string          `json:"plan_sha256"`
	BaseRef                 vocab.BranchRef  `json:"base_ref"`
	PriorReviewedSHA        *vocab.CommitOID `json:"prior_reviewed_sha"`
	ReviewMode              *string          `json:"review_mode"`
	MergedChildCount        int              `json:"merged_child_count"`
}

type MergedChildRecord struct {
	ChildRef     vocab.BranchRef   `json:"child_ref"`
	InstanceID   string            `json:"instance_id"`
	VerifiedSHA  vocab.CommitOID   `json:"verified_sha"`
	ParentBefore vocab.CommitOID   `json:"parent_before"`
	ParentAfter  vocab.CommitOID   `json:"parent_after"`
	ChangedFiles []string          `json:"changed_files"`
	MergeParents []vocab.CommitOID `json:"merge_parents"`
}

type BranchInstanceSnapshot struct {
	TargetRef                   vocab.BranchRef      `json:"target_ref"`
	InstanceID                  string               `json:"instance_id"`
	ContractVersion             int                  `json:"contract_version"`
	Contract                    BranchContract       `json:"contract"`
	Reviews                     []BranchReviewRecord `json:"reviews"`
	MergedVerifiedSHA           *vocab.CommitOID     `json:"merged_verified_sha"`
	MergedChildren              []MergedChildRecord  `json:"merged_children"`
	Coordinator                 string               `json:"coordinator"`
	GateVerifiedSHA             *vocab.CommitOID     `json:"gate_verified_sha"`
	GateVerifiedContractVersion *int                 `json:"gate_verified_contract_version"`
}

func NewBranchInstanceSnapshot(ref vocab.BranchRef, instanceID string) BranchInstanceSnapshot {
	return BranchInstanceSnapshot{
		TargetRef: ref, InstanceID: instanceID, ContractVersion: 1, Contract: DefaultBranchContract(),
		Reviews: []BranchReviewRecord{}, MergedChildren: []MergedChildRecord{}, Coordinator: DefaultCoordinator,
	}
}
