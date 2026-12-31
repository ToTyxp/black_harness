package reviewengine

import (
	"slices"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

const (
	trunkFinal  = "trunk_final"
	incremental = "incremental"
	gateOnly    = "gate_only_skip"
)

type Route struct {
	Mode         reviewpolicy.ReviewModeSpec
	Children     []worktree.MergedChildRecord
	PriorSHA     *vocab.CommitOID
	CarriedItems []string
}

type RouteOptions struct {
	Digest            *string
	Frozen            bool
	Prior             map[string]any
	Focus             string
	ExtraProtect      []string
	FullSuiteVerified bool
	ForceFull         bool
}

func requireTrunk(r worktree.BranchReviewSnapshot) error {
	if r.BaseRef != vocab.MainRef || r.Contract.BaseRef != vocab.MainRef {
		return reviewArgument("SUBBRANCH_REVIEW_DISALLOWED", string(r.TargetRef))
	}
	return nil
}

func (route Route) MultiAgent(requested *bool, fileCount int) bool {
	if requested != nil {
		return *requested
	}
	files, children := route.Mode.AutoMultiAgentMinFiles, route.Mode.AutoMultiAgentMinChildren
	return route.Mode.Name == trunkFinal && ((files != nil && fileCount >= *files) || (children != nil && len(route.Children) >= *children))
}

func sameDigest(a, b *string) bool {
	return a == b || a != nil && b != nil && *a == *b
}

func sameObjective(r worktree.BranchReviewSnapshot, row worktree.BranchReviewRecord, digest *string) bool {
	return row.ContractVersion == r.ContractVersion && row.BaseRef == r.BaseRef && sameDigest(row.PlanSHA256, digest) &&
		review.HasFrozenObjectiveEvidence(r.Contract, row, r.Reviews, false)
}

// A passing review of a different tip cannot clear a blocker for this tip.
func unresolvedBlocker(r worktree.BranchReviewSnapshot, digest *string) bool {
	aligned := false
	for _, row := range slices.Backward(r.Reviews) {
		if row.ContractVersion != r.ContractVersion || (aligned && row.ReviewedSHA != r.HeadSHA) {
			continue
		}
		if row.Verdict == "ISSUES_FOUND" || !row.IntentAligned {
			return true
		}
		if sameObjective(r, row, digest) {
			if row.ReviewedSHA == r.HeadSHA {
				return false
			}
			aligned = true
		}
	}
	return false
}

func priorCoversSnapshot(r worktree.BranchReviewSnapshot, last worktree.BranchReviewRecord, opts RouteOptions) bool {
	if !sameObjective(r, last, opts.Digest) || opts.Prior["verdict"] != last.Verdict || opts.Prior["intent_aligned"] != last.IntentAligned {
		return false
	}
	if last.MainBaseSHA == r.MainBaseSHA {
		if r.MergeBaseSHA == nil || *r.MergeBaseSHA == "" || r.PriorMergeBaseSHA == nil || *r.MergeBaseSHA != *r.PriorMergeBaseSHA {
			return false
		}
	} else if !r.ZeroOverlapSyncProven {
		return false
	}

	if len(r.MergedChildren) == 0 {
		return true
	}
	// HasFrozenObjectiveEvidence already requires a linked full root and the
	// identical merged-child count throughout the inherited prefix. Distinct
	// children can share a landing, so the count and each landing both matter.
	if !r.MergedChildrenChainValid || last.Round != len(r.Reviews) || len(r.MergedChildren) > last.MergedChildCount {
		return false
	}
	for _, child := range r.MergedChildren {
		if !slices.Contains(r.PriorCoveredLandings, child.ParentAfter) {
			return false
		}
	}
	return true
}

func canSkipTurn(r worktree.BranchReviewSnapshot, last worktree.BranchReviewRecord, opts RouteOptions) bool {
	if !opts.FullSuiteVerified || !r.ZeroOverlapSyncProven || opts.Focus != "" || last.MainBaseSHA == r.MainBaseSHA ||
		last.Verdict != "PASS" || r.MergeBaseSHA == nil || *r.MergeBaseSHA != r.MainBaseSHA {
		return false
	}
	for _, path := range opts.ExtraProtect {
		if !slices.Contains(r.Contract.Protect, path) {
			return false
		}
	}
	return !unresolvedBlocker(r, opts.Digest) && review.HasFrozenObjectiveEvidence(r.Contract, last, r.Reviews, true)
}

// ChooseRoute considers only the latest instance-local record and the archive
// validated by ParseReport. A stale or missing fact widens the review scope.
func ChooseRoute(r worktree.BranchReviewSnapshot, p reviewpolicy.ReviewPolicy, opts RouteOptions) (Route, error) {
	if err := requireTrunk(r); err != nil {
		return Route{}, err
	}
	return chooseTrunkRoute(r, p, opts), nil
}

func chooseTrunkRoute(r worktree.BranchReviewSnapshot, p reviewpolicy.ReviewPolicy, opts RouteOptions) Route {
	full := Route{Mode: p.Modes[trunkFinal], Children: r.MergedChildren}
	if opts.ForceFull || !opts.Frozen || len(r.Reviews) == 0 || opts.Prior == nil || (r.PlanSHA256 != nil && !sameDigest(r.PlanSHA256, opts.Digest)) {
		return full
	}
	last := r.Reviews[len(r.Reviews)-1]
	if !priorCoversSnapshot(r, last, opts) {
		return full
	}
	if canSkipTurn(r, last, opts) {
		carried := []string{}
		for _, item := range opts.Prior["open_items"].([]any) {
			carried = append(carried, item.(string))
		}
		return Route{Mode: p.Modes[gateOnly], Children: r.MergedChildren, PriorSHA: &last.ReviewedSHA, CarriedItems: carried}
	}
	if r.IncrementalAncestorValid && r.PriorReviewedSHA != nil && *r.PriorReviewedSHA == last.ReviewedSHA {
		return Route{Mode: p.Modes[incremental], Children: r.MergedChildren, PriorSHA: &last.ReviewedSHA}
	}
	return full
}
