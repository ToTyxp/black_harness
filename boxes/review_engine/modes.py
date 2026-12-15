"""Select the review scope from instance-local review and merge evidence."""

from dataclasses import dataclass, replace
import os
import re
import subprocess
from typing import Any

from contracts.review_contract import ReviewModeSpec, ReviewPolicy
from contracts.worktree_contract import BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord
from vocab import COMMIT_OID_RE, CommitOid

from .report import archived_report


@dataclass(frozen=True)
class ChildEvidence:
    child: MergedChildRecord
    reviewed: bool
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
            or (children is not None and len(self.children) >= children)
        )


def _child_evidence(child: MergedChildRecord, review: BranchReviewSnapshot,
                    digest: str | None, policy: ReviewPolicy) -> ChildEvidence:
    if (child.review_passed is True and child.parent_instance_id == review.instance_id
            and child.parent_contract_version == review.contract_version and child.parent_plan_sha256 == digest):
        report = archived_report(child.review_out_path, policy.report_schema)
        if report and report["verdict"] == "PASS" and report["intent_aligned"]:
            return ChildEvidence(child, True, tuple(report["open_items"]))
    return ChildEvidence(child, False)


def _same_objective(review: BranchReviewSnapshot, row: BranchReviewRecord, digest: str | None) -> bool:
    return (row.contract_version == review.contract_version and row.base_ref == review.base_ref
            and row.frozen_objective_reviewed is True and row.plan_sha256 == digest)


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


def _prior_covers_landing(review: BranchReviewSnapshot, landing: CommitOid) -> bool:
    prior = review.prior_reviewed_sha
    if not all(isinstance(oid, str) and COMMIT_OID_RE.fullmatch(oid) for oid in (landing, prior)):
        return False
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull, GIT_NO_LAZY_FETCH="1",
               GIT_CEILING_DIRECTORIES=str(review.sandbox_cwd.parent))
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(review.sandbox_cwd),
             "merge-base", "--is-ancestor", landing, prior],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _has_uncovered_merge(review: BranchReviewSnapshot, children: tuple[ChildEvidence, ...]) -> bool:
    prior = review.prior_reviewed_sha
    if prior == review.head_sha:
        return False
    if not review.merged_children_chain_valid:
        return any(not item.reviewed for item in children)
    # On a verified chain the latest unreviewed landing includes all earlier
    # ones. A trunk integration commit can sit between merge boundaries.
    for item in reversed(children):
        if prior == item.child.parent_after:
            return False
        if prior == item.child.parent_before:
            return not item.reviewed
        if not item.reviewed:
            return not _prior_covers_landing(review, item.child.parent_after)
    return False


def choose_route(review: BranchReviewSnapshot, policy: ReviewPolicy, *, digest: str | None,
                 frozen: bool, prior: dict[str, Any] | None, focus: str,
                 extra_protect: tuple[str, ...], force_full: bool = False) -> Route:
    modes = policy.modes
    trunk = review.base_ref == "refs/heads/main"
    children = tuple(_child_evidence(child, review, digest, policy) for child in review.merged_children)
    full_mode = modes["trunk_final" if trunk else "subbranch"]
    if not trunk and digest is not None and not review.contract.goal.strip():
        full_mode = replace(full_mode, objective_binding=modes["trunk_final"].objective_binding)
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
        reusable = parent == (review.parent_objective or (None, None, None))

    covered = set(review.trunk_direct_commit_files)
    for item in children:
        covered.update(item.child.changed_files)
    all_reviewed = (trunk and bool(children) and review.merged_children_chain_valid
                    and all(item.reviewed for item in children) and covered.issuperset(review.changed_files))
    seams = bool(review.trunk_direct_commit_files or any(item.open_items for item in children))
    blocked = _blocked(review, digest)
    can_skip = not focus and set(extra_protect).issubset(review.contract.protect) and not blocked
    if can_skip:
        if (reusable and last.verdict == "PASS" and last.intent_aligned and review.zero_overlap_sync_proven
                and last.main_base_sha != review.main_base_sha):
            return Route(modes["gate_only_skip"], children, last.reviewed_sha, tuple(prior["open_items"]))
        if (all_reviewed and not seams and not review.has_direct_branch_runs and review.contract.gate.strip()
                and review.head_sha != review.main_base_sha):
            return Route(modes["gate_only_skip"], children)

    if (reusable and review.incremental_ancestor_valid and review.prior_reviewed_sha == last.reviewed_sha
            and (last.main_base_sha == review.main_base_sha or review.zero_overlap_sync_proven)):
        if trunk and _has_uncovered_merge(review, children):
            return full
        return Route(modes["incremental"], children, last.reviewed_sha)
    if all_reviewed and seams and not blocked:
        return Route(modes["trunk_seam"], children)
    return full
