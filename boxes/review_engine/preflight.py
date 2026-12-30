"""Decide deterministic checks from the pinned checkout and its complete path delta."""

from dataclasses import asdict
import time
from typing import Any

from contracts.policies.review_policy import MAX_PREFLIGHT_WHITESPACE_WARNINGS, ReviewPolicy, is_full_suite_gate
from contracts.ports.review_contract import ReviewPreflightResult
from contracts.ports.worktree_contract import BranchReviewSnapshot, WorktreeOccPort
from contracts.primitives.path_rules import is_metadata_path, matches_path_globs, scope_patterns
from contracts.primitives.source_metrics import collect_hotspot_advisories
from vocab import BbxError


def _attribution(review: BranchReviewSnapshot, paths: set[str]) -> dict[str, Any]:
    candidates = []
    for child in review.merged_children:
        hits = sorted(paths.intersection(child.changed_files))
        if hits:
            candidates.append({"child_ref": child.child_ref, "verified_sha": child.verified_sha,
                               "matched_paths": hits, "match_count": len(hits)})
    candidates.sort(key=lambda row: (-row["match_count"], row["child_ref"]))
    status = "none" if not candidates else "exact" if len(candidates) == 1 else "multiple"
    return {"status": status, "candidates": candidates}


def preflight(occ: WorktreeOccPort, review: BranchReviewSnapshot, gate: str,
              extra_protect: tuple[str, ...], policy: ReviewPolicy) -> ReviewPreflightResult:
    # OCC pins both refs and checks the child worktree before yielding the snapshot.
    if (not review.instance_id or not review.head_sha or not review.main_base_sha
            or review.base_ref != review.contract.base_ref):
        raise BbxError("review", "INVALID_REVIEW_SNAPSHOT", "Incomplete branch identity or inconsistent frozen base.")
    rules = policy.preflight
    protect = list(dict.fromkeys((*review.contract.protect, *extra_protect)))
    try:
        patterns = scope_patterns(protect)
        metadata = {path for path in review.changed_files if is_metadata_path(path)}
        violations = [path for path in review.changed_files
                      if path in metadata or matches_path_globs(path, patterns)]
    except ValueError as exc:
        raise BbxError("review", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc
    diff = review.diff_check
    warnings = diff.whitespace_warnings
    whitespace = {
        "whitespace_warnings": list(warnings[:MAX_PREFLIGHT_WHITESPACE_WARNINGS]),
        "whitespace_warning_count": len(warnings),
        "whitespace_warnings_truncated": len(warnings) > MAX_PREFLIGHT_WHITESPACE_WARNINGS,
    }
    for findings, action, reason, field in (
        (violations, "block" if metadata else rules.protect_violation, "REVIEW_PROTECT_VIOLATION", "violations"),
        (diff.conflict_markers, rules.conflict_markers, "REVIEW_CONFLICT_MARKERS", "conflict_markers"),
    ):
        if findings and action == "block":
            return ReviewPreflightResult(False, {field: findings}, exit_code=1, reason=reason)

    if warnings and rules.whitespace_issues == "block":
        return ReviewPreflightResult(False, whitespace, exit_code=1, reason="REVIEW_WHITESPACE_ISSUES")

    gate_started = time.monotonic()
    result = occ.verify_checkout(review.sandbox_cwd, gate, gate_policy=rules.gate_execution)
    preflight_gate_ms = max(0, int((time.monotonic() - gate_started) * 1000))
    if not result.ok or result.exit_code != 0:
        attribution = _attribution(review, set(result.matched_repo_paths))
        return ReviewPreflightResult(False, {
            "preflight_gate_ms": preflight_gate_ms, "gate_result": asdict(result), "child_attribution": attribution,
        }, exit_code=result.exit_code or 1, reason="REVIEW_GATE_FAILED")
    full = is_full_suite_gate(gate, policy)
    limits = rules.hotspot_advisory
    advisories = collect_hotspot_advisories(
        review.sandbox_cwd, review.changed_files, max_file_lines=limits.max_file_lines,
        max_function_cc=limits.max_function_cc, max_items=limits.max_items, base_sources=review.base_sources,
    )
    return ReviewPreflightResult(True, {
        "head_verified": True, "base_verified": True, "preflight_gate_ms": preflight_gate_ms,
        "hotspot_advisories": list(advisories),
        "protect_check": {"ok": not violations, "protect": protect, "violations": violations},
        "diff_check": {"ok": not diff.conflict_markers, "conflict_markers": list(diff.conflict_markers),
                       **whitespace},
        "gate_verified": {"ok": True, "command": gate, "exit_code": 0, "full_suite_verified": full,
                          "duration_ms": preflight_gate_ms, "queue_wait_ms": result.queue_wait_ms,
                          "forbid_redundant_tests": full and rules.forbid_redundant_tests_when_full_suite},
    })
