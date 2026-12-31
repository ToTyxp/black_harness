package reviewengine

import (
	"cmp"
	"slices"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/sourcemetrics"
	"bbx-go/vocab"
)

func reviewArgument(code, message string) error {
	e := vocab.NewError("review", code, message)
	e.ExitCode = 2
	return e
}

func attribution(children []worktree.MergedChildRecord, paths []string) map[string]any {
	matched := make(map[string]bool, len(paths))
	for _, path := range paths {
		matched[path] = true
	}
	candidates := []map[string]any{}
	for _, child := range children {
		hits := []string{}
		for _, path := range child.ChangedFiles {
			if matched[path] {
				hits = append(hits, path)
			}
		}
		slices.Sort(hits)
		hits = slices.Compact(hits)
		if len(hits) > 0 {
			candidates = append(candidates, map[string]any{"child_ref": string(child.ChildRef), "verified_sha": string(child.VerifiedSHA), "matched_paths": hits, "match_count": len(hits)})
		}
	}
	slices.SortStableFunc(candidates, func(a, b map[string]any) int {
		return cmp.Or(cmp.Compare(b["match_count"].(int), a["match_count"].(int)), cmp.Compare(a["child_ref"].(string), b["child_ref"].(string)))
	})
	status := "multiple"
	switch len(candidates) {
	case 0:
		status = "none"
	case 1:
		status = "exact"
	}
	return map[string]any{"status": status, "candidates": candidates}
}

func gateResult(result worktree.VerifyResult) map[string]any {
	return map[string]any{
		"ok": result.OK, "exit_code": result.ExitCode, "command": result.Command, "output_tail": result.OutputTail,
		"reason": result.Reason, "vacuous": result.Vacuous, "matched_repo_paths": append([]string{}, result.MatchedRepoPaths...),
		"setup_ms": result.SetupMS, "exec_ms": result.ExecMS, "postcheck_ms": result.PostcheckMS, "queue_wait_ms": result.QueueWaitMS,
	}
}

func protectedPaths(changed, protect []string) ([]string, bool, error) {
	patterns, err := pathrules.ScopePatterns(protect)
	if err != nil {
		return nil, false, err
	}
	violations := []string{}
	metadata := false
	for _, path := range changed {
		if pathrules.IsMetadataPath(path) {
			metadata = true
			violations = append(violations, path)
			continue
		}
		matched, err := pathrules.MatchesPathGlobs(path, patterns)
		if err != nil {
			return nil, false, err
		}
		if matched {
			violations = append(violations, path)
		}
	}
	return violations, metadata, nil
}

func validSnapshot(r worktree.BranchReviewSnapshot) bool {
	return r.InstanceID != "" && r.HeadSHA != "" && r.MainBaseSHA != "" && string(r.BaseRef) == r.Contract.BaseRef
}

func blocked(reason string, details map[string]any, exit int) review.ReviewPreflightResult {
	return review.NewReviewPreflightResult(false, details, exit, &reason)
}

// Preflight uses the complete path delta and runs the pinned gate only after
// deterministic protection, conflict and whitespace checks allow it.
func Preflight(occ worktree.WorktreeOccPort, r worktree.BranchReviewSnapshot, gate string, extraProtect []string, policy reviewpolicy.ReviewPolicy) (review.ReviewPreflightResult, error) {
	if !validSnapshot(r) {
		return review.ReviewPreflightResult{}, vocab.NewError("review", "INVALID_REVIEW_SNAPSHOT", "Incomplete branch identity or inconsistent frozen base.")
	}
	rules := policy.Preflight
	protect := []string{}
	for _, path := range slices.Concat(r.Contract.Protect, extraProtect) {
		if !slices.Contains(protect, path) {
			protect = append(protect, path)
		}
	}
	violations, metadata, err := protectedPaths(r.ChangedFiles, protect)
	if err != nil {
		return review.ReviewPreflightResult{}, reviewArgument("INVALID_ARGUMENTS", err.Error())
	}
	if len(violations) > 0 && (metadata || rules.ProtectViolation == "block") {
		return blocked("REVIEW_PROTECT_VIOLATION", map[string]any{"violations": violations}, 1), nil
	}
	conflicts := r.DiffCheck.ConflictMarkers
	if len(conflicts) > 0 && rules.ConflictMarkers == "block" {
		return blocked("REVIEW_CONFLICT_MARKERS", map[string]any{"conflict_markers": conflicts}, 1), nil
	}
	warnings := r.DiffCheck.WhitespaceWarnings
	limit := min(len(warnings), reviewpolicy.MaxPreflightWhitespaceWarnings)
	diff := map[string]any{
		"whitespace_warnings":           append([]string{}, warnings[:limit]...),
		"whitespace_warning_count":      len(warnings),
		"whitespace_warnings_truncated": limit < len(warnings),
	}
	if len(warnings) > 0 && rules.WhitespaceIssues == "block" {
		return blocked("REVIEW_WHITESPACE_ISSUES", diff, 1), nil
	}
	start := time.Now()
	result, err := occ.VerifyCheckout(r.SandboxCWD, gate, &rules.GateExecution)
	elapsed := int(time.Since(start).Milliseconds())
	if err != nil {
		return review.ReviewPreflightResult{}, err
	}
	if !result.OK || result.ExitCode != 0 {
		return blocked("REVIEW_GATE_FAILED", map[string]any{
			"preflight_gate_ms": elapsed, "gate_result": gateResult(result),
			"child_attribution": attribution(r.MergedChildren, result.MatchedRepoPaths),
		}, cmp.Or(result.ExitCode, 1)), nil
	}
	full := reviewpolicy.IsFullSuiteGate(gate, &policy)
	limits := rules.HotspotAdvisory
	advisories := sourcemetrics.CollectHotspotAdvisories(r.SandboxCWD, r.ChangedFiles, limits.MaxFileLines, limits.MaxFunctionCC, limits.MaxItems, r.BaseSources)
	diff["ok"] = len(conflicts) == 0
	diff["conflict_markers"] = append([]string{}, conflicts...)
	return review.NewReviewPreflightResult(true, map[string]any{
		"head_verified": true, "base_verified": true, "preflight_gate_ms": elapsed,
		"hotspot_advisories": append([]string{}, advisories...),
		"protect_check":      map[string]any{"ok": len(violations) == 0, "protect": protect, "violations": violations},
		"diff_check":         diff,
		"gate_verified":      map[string]any{"ok": true, "command": gate, "exit_code": 0, "full_suite_verified": full, "duration_ms": elapsed, "queue_wait_ms": result.QueueWaitMS, "forbid_redundant_tests": full && rules.ForbidRedundantTestsWhenFullSuite},
	}, 0, nil), nil
}
