"""Select the review scope from instance-local review and merge evidence."""

from dataclasses import dataclass
from typing import Any

from contracts.policies.review_policy import ReviewModeSpec, ReviewPolicy
from contracts.ports.review_contract import has_frozen_objective_evidence
from contracts.ports.worktree_contract import BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord
from vocab import MAIN_REF, BbxError, CommitOid


def require_trunk(review: BranchReviewSnapshot) -> None:
    if review.base_ref != MAIN_REF or review.contract.base_ref != MAIN_REF:
        raise BbxError("review", "SUBBRANCH_REVIEW_DISALLOWED", review.target_ref, exit_code=2)


@dataclass(frozen=True)
class Route:
    mode: ReviewModeSpec
    children: tuple[MergedChildRecord, ...]
    prior_sha: CommitOid | None = None
    carried_items: tuple[str, ...] = ()

    def multi_agent(self, requested: bool | None, file_count: int) -> bool:
        if requested is not None:
            return requested
        files = self.mode.auto_multi_agent_min_files
        children = self.mode.auto_multi_agent_min_children
        return self.mode.name == "trunk_final" and (
            (files is not None and file_count >= files)
            or (children is not None and len(self.children) >= children)
        )


def _same_objective(review: BranchReviewSnapshot, row: BranchReviewRecord, digest: str | None) -> bool:
    return (row.contract_version == review.contract_version and row.base_ref == review.base_ref
            and row.plan_sha256 == digest and has_frozen_objective_evidence(review.contract, row, review.reviews))


def _semantic_child_count(review: BranchReviewSnapshot, digest: str | None) -> int:
    # Only a full review establishes coverage of the merge log.
    # Delta and sync rounds inherit that prefix through consecutive SHA links.
    row = review.reviews[-1]
    if row.round != len(review.reviews):
        return 0
    while row.review_mode in ("incremental", "gate_only_skip"):
        if row.round <= 1 or not row.prior_reviewed_sha:
            return 0
        prior = review.reviews[row.round - 2]
        if (prior.round != row.round - 1 or prior.reviewed_sha != row.prior_reviewed_sha
                or prior.merged_child_count > row.merged_child_count or not _same_objective(review, prior, digest)):
            return 0
        row = prior
    return row.merged_child_count if row.review_mode == "trunk_final" and not row.gate_only_refresh else 0


def _blocked(review: BranchReviewSnapshot, digest: str | None) -> bool:
    # Advancing HEAD does not resolve a blocker. A later aligned review can
    # supersede it, but a PASS for another tip cannot clear this tip's blocker.
    aligned = False
    for row in reversed(review.reviews):
        if row.contract_version != review.contract_version or (aligned and row.reviewed_sha != review.head_sha):
            continue
        if row.verdict == "ISSUES_FOUND" or not row.intent_aligned:
            return True
        if _same_objective(review, row, digest):
            if row.reviewed_sha == review.head_sha:
                return False
            aligned = True
    return False


def _prior_covers_snapshot(review: BranchReviewSnapshot, last: BranchReviewRecord,
                           digest: str | None, prior: dict[str, Any]) -> bool:
    if (not _same_objective(review, last, digest) or prior["verdict"] != last.verdict
            or prior["intent_aligned"] != last.intent_aligned):
        return False

    # Syncing the same base tip can change the three-dot diff even for an empty HEAD delta.
    if last.main_base_sha == review.main_base_sha:
        if not review.merge_base_sha or review.prior_merge_base_sha != review.merge_base_sha:
            return False
    elif not review.zero_overlap_sync_proven:
        return False

    children = review.merged_children
    if children:
        # Distinct merges can share a landing SHA. Check the reviewed prefix too.
        if (not review.merged_children_chain_valid or len(children) > last.merged_child_count
                or len(children) > _semantic_child_count(review, digest)):
            return False
        landings = set(review.prior_covered_landings)
        return all(child.parent_after in landings for child in children)
    return True


def choose_route(review: BranchReviewSnapshot, policy: ReviewPolicy, *, digest: str | None,
                 frozen: bool, prior: dict[str, Any] | None, focus: str,
                 extra_protect: tuple[str, ...], full_suite_verified: bool, force_full: bool = False) -> Route:
    require_trunk(review)
    modes = policy.modes
    children = review.merged_children
    full = Route(modes["trunk_final"], children)
    if (force_full or not frozen or not review.reviews or prior is None
            or (review.plan_sha256 is not None and review.plan_sha256 != digest)):
        return full

    # Review history belongs to this snapshot's instance. Never search past the
    # latest record for a more favorable ancestor or a matching plan.
    last = review.reviews[-1]
    reusable = _prior_covers_snapshot(review, last, digest, prior)
    can_skip = not focus and set(extra_protect).issubset(review.contract.protect) and not _blocked(review, digest)
    if (can_skip and reusable and last.verdict == "PASS" and last.intent_aligned
            and review.zero_overlap_sync_proven and last.main_base_sha != review.main_base_sha
            and full_suite_verified and review.merge_base_sha == review.main_base_sha
            and has_frozen_objective_evidence(review.contract, last, review.reviews, require_passing_root=True)):
        return Route(modes["gate_only_skip"], children, last.reviewed_sha, tuple(prior["open_items"]))

    if reusable and review.incremental_ancestor_valid and review.prior_reviewed_sha == last.reviewed_sha:
        return Route(modes["incremental"], children, last.reviewed_sha)
    return full
