"""Select the review scope from instance-local review and merge evidence."""

from dataclasses import dataclass, replace
import re
from typing import Any

from contracts.policies.review_policy import ReviewModeSpec, ReviewPolicy
from contracts.ports.review_contract import has_frozen_objective_evidence
from contracts.ports.worktree_contract import BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord
from vocab import MAIN_REF, CommitOid

from .report import archived_report


@dataclass(frozen=True)
class ChildEvidence:
    child: MergedChildRecord
    reviewed: bool
    assumptions: tuple[str, ...] = ()
    open_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Route:
    mode: ReviewModeSpec
    children: tuple[ChildEvidence, ...]
    prior_sha: CommitOid | None = None
    carried_items: tuple[str, ...] = ()

    def multi_agent(self, requested: bool | None, file_count: int) -> bool:
        if requested is not None:
            return requested
        files = self.mode.auto_multi_agent_min_files
        children = self.mode.auto_multi_agent_min_children
        return self.mode.name == "trunk_final" and (
            (files is not None and file_count >= files)
            or (children is not None and sum(not item.reviewed for item in self.children) >= children)
        )


def _child_evidence(child: MergedChildRecord, review: BranchReviewSnapshot,
                    digest: str | None, policy: ReviewPolicy) -> ChildEvidence:
    if (child.review_passed is True and child.parent_instance_id == review.instance_id
            and child.parent_contract_version == review.contract_version and child.parent_plan_sha256 == digest):
        report = archived_report(child.review_out_path, policy.report_schema)
        if report and report["verdict"] == "PASS" and report["intent_aligned"]:
            return ChildEvidence(child, True, tuple(report["assumptions"]), tuple(report["open_items"]))
    return ChildEvidence(child, False)


def _same_objective(review: BranchReviewSnapshot, row: BranchReviewRecord, digest: str | None) -> bool:
    return (row.contract_version == review.contract_version and row.base_ref == review.base_ref
            and row.plan_sha256 == digest and has_frozen_objective_evidence(review.contract, row, review.reviews))


def _semantic_child_count(review: BranchReviewSnapshot, digest: str | None) -> int:
    # Only a grouped full review covers children without their own evidence.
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


def _full_review_requested(focus: str) -> bool:
    # Ordinary watchpoints supplement a delta review. Explicit full reviews widen it.
    return bool(re.search(
        r"\b(?:full|complete|entire|whole)\b|full_review|from scratch|review everything"
        r"|全量|全面|完整复?审|全审|全案",
        focus, re.I,
    ))


def choose_route(review: BranchReviewSnapshot, policy: ReviewPolicy, *, digest: str | None,
                 frozen: bool, prior: dict[str, Any] | None, focus: str,
                 extra_protect: tuple[str, ...], force_full: bool = False) -> Route:
    modes = policy.modes
    trunk = review.base_ref == MAIN_REF
    children = tuple(_child_evidence(child, review, digest, policy) for child in review.merged_children)
    full_mode = modes["trunk_final" if trunk else "subbranch"]
    if not trunk:
        if digest is not None and not review.contract.goal.strip():
            full_mode = replace(full_mode, objective_binding=modes["trunk_final"].objective_binding)
        if any(not item.reviewed for item in children):
            # Group delegated changes for full review while retaining the branch's own objective.
            full_mode = replace(modes["trunk_final"], objective_binding=full_mode.objective_binding)
    full = Route(full_mode, children)
    if (force_full or _full_review_requested(focus) or not frozen
            or (review.plan_sha256 is not None and review.plan_sha256 != digest)):
        return full

    # Review history belongs to this snapshot's instance. Never search past the
    # latest record for a more favorable ancestor or a matching plan.
    last = review.reviews[-1] if review.reviews else None
    reusable = (last is not None and prior is not None and _same_objective(review, last, digest)
                and prior["verdict"] == last.verdict and prior["intent_aligned"] == last.intent_aligned)
    if reusable and not trunk:
        parent = (last.parent_instance_id, last.parent_contract_version, last.parent_plan_sha256)
        reusable = (parent == (review.parent_objective or (None, None, None))
                    and last.merged_child_count == len(children))

    # Syncing the same base tip can change the three-dot diff even for an empty HEAD delta.
    if reusable:
        if last.main_base_sha == review.main_base_sha:
            if not review.merge_base_sha or review.prior_merge_base_sha != review.merge_base_sha:
                return full
        elif not review.zero_overlap_sync_proven:
            return full

    covered = set(review.trunk_direct_commit_files)
    for item in children:
        covered.update(item.child.changed_files)
    all_reviewed = (trunk and bool(children) and review.merged_children_chain_valid
                    and all(item.reviewed for item in children) and covered.issuperset(review.changed_files))
    blocked = _blocked(review, digest)
    if reusable and children:
        # The merge log is append-only. Two children can land at the same SHA,
        # so ancestry alone cannot prove the prior review saw both reports.
        landings = set(review.prior_covered_landings) if review.merged_children_chain_valid else set()
        semantic_count = _semantic_child_count(review, digest)
        for index, item in enumerate(children):
            if item.child.parent_after not in landings or index >= last.merged_child_count:
                return Route(modes["trunk_seam"], children) if all_reviewed and not blocked else full
            if not item.reviewed and index >= semantic_count:
                return full

    can_skip = not focus and set(extra_protect).issubset(review.contract.protect) and not blocked
    if (trunk and can_skip and reusable and last.verdict == "PASS" and last.intent_aligned
            and review.zero_overlap_sync_proven and last.main_base_sha != review.main_base_sha):
        # Grouped coverage permits delta review, but exempt children still require a model on sync.
        if any(item.child.review_out_path is None for item in children):
            return full
        return Route(modes["gate_only_skip"], children, last.reviewed_sha, tuple(prior["open_items"]))

    if reusable and review.incremental_ancestor_valid and review.prior_reviewed_sha == last.reviewed_sha:
        return Route(modes["incremental"], children, last.reviewed_sha)
    if all_reviewed and not blocked:
        return Route(modes["trunk_seam"], children)
    return full
