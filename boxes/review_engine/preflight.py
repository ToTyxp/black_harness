"""Decide deterministic checks from the pinned checkout and its complete path delta."""

from fnmatch import fnmatchcase
from typing import Any
from unicodedata import normalize

from contracts.policies.review_policy import MAX_PREFLIGHT_WHITESPACE_WARNINGS, ReviewPolicy, is_full_suite_gate
from contracts.ports.review_contract import ReviewPreflightResult
from contracts.ports.worktree_contract import BranchReviewSnapshot, WorktreeOccPort
from vocab import BbxError


def _parts(value: str) -> list[str]:
    return normalize("NFD", value).casefold().split("/")


def _pattern(value: str) -> list[str]:
    value = value.strip()
    if value.endswith("/"):
        value = value.rstrip("/") + "/**"
    parts = _parts(value)
    if value.startswith("~") or "\\" in value or "\0" in value or any(p in ("", ".", "..") for p in parts):
        raise BbxError("review", "INVALID_ARGUMENTS", f"Invalid protection pattern: {value!r}", exit_code=2)
    return parts


def _matches(parts: list[str], pattern: list[str]) -> bool:
    # A single wildcard stays inside its path component. ** consumes zero or more.
    offsets = {0}
    for token in pattern:
        if token == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {i + 1 for i in offsets if i < len(parts)
                       and (parts[i] == token or fnmatchcase(parts[i], token))}
        if not offsets:
            return False
    return len(parts) in offsets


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
    patterns = [_pattern(p) for p in protect]
    violations = []
    for path in review.changed_files:
        parts = _parts(path)
        if any(_matches(parts, pattern) for pattern in patterns):
            violations.append(path)
    diff = review.diff_check
    warnings = diff.whitespace_warnings
    whitespace = {
        "whitespace_warnings": list(warnings[:MAX_PREFLIGHT_WHITESPACE_WARNINGS]),
        "whitespace_warning_count": len(warnings),
        "whitespace_warnings_truncated": len(warnings) > MAX_PREFLIGHT_WHITESPACE_WARNINGS,
    }
    for findings, action, reason, field in (
        (violations, rules.protect_violation, "REVIEW_PROTECT_VIOLATION", "violations"),
        (diff.conflict_markers, rules.conflict_markers, "REVIEW_CONFLICT_MARKERS", "conflict_markers"),
    ):
        if findings and action == "block":
            return ReviewPreflightResult(False, {field: findings}, exit_code=1, reason=reason)

    if warnings and rules.whitespace_issues == "block":
        return ReviewPreflightResult(False, whitespace, exit_code=1, reason="REVIEW_WHITESPACE_ISSUES")

    result = occ.verify_checkout(review.sandbox_cwd, gate)
    if not result["ok"] or result["exit_code"] != 0:
        attribution = _attribution(review, set(result.get("matched_repo_paths", ())))
        return ReviewPreflightResult(False, {"gate_result": result, "child_attribution": attribution},
                                     exit_code=result["exit_code"] or 1, reason="REVIEW_GATE_FAILED")
    full = is_full_suite_gate(gate, policy)
    return ReviewPreflightResult(True, {
        "head_verified": True, "base_verified": True,
        "protect_check": {"ok": not violations, "protect": protect, "violations": violations},
        "diff_check": {"ok": not diff.conflict_markers, "conflict_markers": list(diff.conflict_markers),
                       **whitespace},
        "gate_verified": {"ok": True, "command": gate, "exit_code": 0, "full_suite_verified": full,
                          "forbid_redundant_tests": full and rules.forbid_redundant_tests_when_full_suite},
    })
