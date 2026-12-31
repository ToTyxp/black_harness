// Package review owns review requests, evidence inheritance and the review wire projection.
package review

import (
	"reflect"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type ReviewRequest struct {
	Repo        string   `json:"repo"`
	Branch      string   `json:"branch"`
	Gate        *string  `json:"gate"`
	Plan        *string  `json:"plan"`
	PriorReview *string  `json:"prior_review"`
	Focus       *string  `json:"focus"`
	Protect     []string `json:"protect"`
	Out         *string  `json:"out"`
	AgySession  *string  `json:"agy_session"`
	Model       *string  `json:"model"`
	Effort      *string  `json:"effort"`
	MultiAgent  *bool    `json:"multi_agent"`
}

func NewReviewRequest(repo, branch string) ReviewRequest {
	return ReviewRequest{Repo: repo, Branch: branch, Protect: []string{}}
}

type ReviewPort interface {
	RunReview(request ReviewRequest) (ReviewOutcome, error)
}

func samePlan(a, b *string) bool { return a == b || a != nil && b != nil && *a == *b }

func canInherit(record, prior snapshot.BranchReviewRecord) bool {
	return prior.Round == record.Round-1 && record.PriorReviewedSHA != nil && prior.ReviewedSHA == *record.PriorReviewedSHA &&
		prior.ContractVersion == record.ContractVersion && prior.BaseRef == vocab.MainRef &&
		prior.IntentAligned && samePlan(prior.PlanSHA256, record.PlanSHA256) &&
		prior.MergedChildCount == record.MergedChildCount
}

// HasFrozenObjectiveEvidence follows only the identical merged-child prefix.
// Gate-only refreshes also require a passing predecessor and a passing root.
func HasFrozenObjectiveEvidence(contract snapshot.BranchContract, record snapshot.BranchReviewRecord, history []snapshot.BranchReviewRecord, requirePassingRoot bool) bool {
	if contract.BaseRef != vocab.MainRef || record.BaseRef != vocab.MainRef || !record.IntentAligned {
		return false
	}
	for record.ReviewMode != nil && (*record.ReviewMode == "incremental" || *record.ReviewMode == "gate_only_skip") {
		if !record.FrozenObjectiveReviewed || record.Round <= 1 || record.Round > len(history) {
			return false
		}
		prior := history[record.Round-2]
		if !canInherit(record, prior) {
			return false
		}
		if *record.ReviewMode == "gate_only_skip" || record.GateOnlyRefresh {
			requirePassingRoot = true
			if prior.Verdict != "PASS" {
				return false
			}
		}
		record = prior
	}
	return record.FrozenObjectiveReviewed && !record.GateOnlyRefresh && record.ReviewMode != nil &&
		*record.ReviewMode == "trunk_final" && (!requirePassingRoot || record.Verdict == "PASS")
}

// Copy JSON containers without erasing integers or typed slices via a JSON round trip.
func detach(value reflect.Value) reflect.Value {
	if (value.Kind() == reflect.Map || value.Kind() == reflect.Slice) && value.IsNil() {
		return value
	}
	switch value.Kind() {
	case reflect.Interface:
		if !value.IsNil() {
			return detach(value.Elem())
		}
	case reflect.Map:
		result := reflect.MakeMapWithSize(value.Type(), value.Len())
		items := value.MapRange()
		for items.Next() {
			result.SetMapIndex(items.Key(), detach(items.Value()))
		}
		return result
	case reflect.Slice:
		result := reflect.MakeSlice(value.Type(), value.Len(), value.Len())
		for i := 0; i < value.Len(); i++ {
			result.Index(i).Set(detach(value.Index(i)))
		}
		return result
	}
	return value
}

func detached(input map[string]any) map[string]any {
	if input == nil {
		return map[string]any{}
	}
	return detach(reflect.ValueOf(input)).Interface().(map[string]any)
}

type ReviewPreflightResult struct {
	OK       bool
	details  map[string]any
	ExitCode int
	Reason   *string
}

func NewReviewPreflightResult(ok bool, details map[string]any, exitCode int, reason *string) ReviewPreflightResult {
	if reason != nil {
		text := *reason
		reason = &text
	}
	return ReviewPreflightResult{ok, detached(details), exitCode, reason}
}

func (p ReviewPreflightResult) Details() map[string]any { return detached(p.details) }

func (p ReviewPreflightResult) ToDict() map[string]any {
	result := p.Details()
	result["ok"] = p.OK
	if p.OK {
		delete(result, "exit_code")
		delete(result, "reason")
	} else {
		result["exit_code"] = p.ExitCode
		result["reason"] = nil
		if p.Reason != nil {
			result["reason"] = *p.Reason
		}
	}
	return result
}

type ReviewEnvelope struct {
	ReviewMode      reviewpolicy.ReviewMode
	Branch          string
	HeadSHA         string
	BaseRef         string
	BaseSHA         string
	DiffStat        string
	BaseRefreshOnly bool
	PreflightChecks ReviewPreflightResult
	objective       map[string]any
	scope           map[string]any
	MultiAgent      bool
}

func NewReviewEnvelope(mode reviewpolicy.ReviewMode, branch, headSHA, baseRef, baseSHA, diffStat string,
	baseRefreshOnly bool, preflight ReviewPreflightResult, objective, scope map[string]any, multiAgent bool) ReviewEnvelope {
	if preflight.Reason != nil {
		text := *preflight.Reason
		preflight.Reason = &text
	}
	return ReviewEnvelope{mode, branch, headSHA, baseRef, baseSHA, diffStat, baseRefreshOnly, preflight, detached(objective), detached(scope), multiAgent}
}

func (e ReviewEnvelope) Objective() map[string]any { return detached(e.objective) }
func (e ReviewEnvelope) Scope() map[string]any     { return detached(e.scope) }

func (e ReviewEnvelope) ToDict() map[string]any {
	return map[string]any{
		"review_mode": e.ReviewMode, "branch": e.Branch, "head_sha": e.HeadSHA, "base_ref": e.BaseRef,
		"base_sha": e.BaseSHA, "main_base_sha": e.BaseSHA, "diff_stat": e.DiffStat, "base_refresh_only": e.BaseRefreshOnly,
		"preflight_checks": e.PreflightChecks.ToDict(), "objective": e.Objective(), "scope": e.Scope(), "multi_agent": e.MultiAgent,
	}
}

type ReviewOutcome struct {
	receipt  map[string]any
	ExitCode int
}

func NewReviewOutcome(receipt map[string]any, exitCode int) ReviewOutcome {
	return ReviewOutcome{detached(receipt), exitCode}
}
func (o ReviewOutcome) Receipt() map[string]any { return detached(o.receipt) }
func (o ReviewOutcome) ToDict() map[string]any  { return o.Receipt() }
