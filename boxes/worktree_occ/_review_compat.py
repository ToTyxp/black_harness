"""Project frozen facts onto the legacy BranchReviewSnapshot boolean fields."""

from dataclasses import replace

from vocab import BbxError

from .hooks.rules import fold, matches


def _has_blocking_review(snapshot, head_sha, plan_sha256):
    for row in reversed(snapshot.reviews):
        if row.contract_version != snapshot.contract_version or row.reviewed_sha != head_sha:
            continue
        if row.verdict == "ISSUES_FOUND":
            return True
        if (row.verdict == "PASS" and row.intent_aligned is True and row.frozen_objective_reviewed is True
                and row.base_ref == snapshot.contract.base_ref and row.plan_sha256 == plan_sha256
                and (not snapshot.contract.plan or plan_sha256 is not None)):
            return False
    return False


def legacy_fields(facts, aligned):
    last = facts.reviews[-1] if facts.reviews else None
    blocked = bool(facts.merged_children and _has_blocking_review(facts, facts.head_sha, facts.plan_sha256))
    eligible = aligned and facts.zero_overlap_sync_proven and not blocked
    patterns = tuple(map(fold, facts.contract.protect))
    aggregated = bool(
        facts.contract.gate.strip() and facts.merged_children and facts.head_sha != facts.main_base_sha
        and (not facts.contract.plan or facts.plan_sha256) and not blocked
        and facts.merged_children_chain_valid and not facts.has_direct_branch_runs
        and not facts.trunk_direct_commit_files
        and all(row.review_passed is True and row.parent_instance_id == facts.instance_id
                and row.parent_contract_version == facts.contract_version
                and row.parent_plan_sha256 == facts.plan_sha256 for row in facts.merged_children)
        and not any(matches(fold(path), pattern) for path in facts.changed_files for pattern in patterns)
    )
    return replace(facts, zero_overlap_eligible=eligible, last_passed_round=last.round if eligible else None,
                   last_plan_sha256=last.plan_sha256 if eligible else None, aggregated_children_eligible=aggregated,
                   aggregated_plan_sha256=facts.plan_sha256 if aggregated else None)


def legacy_sync_refresh(review, plan_sha256):
    """Validate refresh requests from callers that do not supply a review mode."""
    if not (review.zero_overlap_eligible or review.aggregated_children_eligible):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Missing refresh evidence")
    expected = review.aggregated_plan_sha256 if review.aggregated_children_eligible else review.last_plan_sha256
    if review.contract.plan and (not plan_sha256 or plan_sha256 != expected):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Refresh requires matching plan evidence")
    return not review.aggregated_children_eligible
