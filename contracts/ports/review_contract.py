"""Review capability and handoff contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional, Protocol, Tuple

from contracts.policies.review_policy import ReviewMode
from vocab import MAIN_REF
from .worktree_contract import BranchContract, BranchReviewRecord


@dataclass(frozen=True)
class ReviewRequest:
    repo: Path
    branch: str
    gate: Optional[str] = None
    plan: Optional[str] = None
    prior_review: Optional[str] = None
    focus: Optional[str] = None
    protect: Tuple[str, ...] = ()
    out: Optional[Path] = None
    agy_session: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    multi_agent: Optional[bool] = None


def has_frozen_objective_evidence(
    contract: BranchContract, record: BranchReviewRecord, history: Tuple[BranchReviewRecord, ...],
) -> bool:
    if contract.base_ref == MAIN_REF:
        # Delta and sync rounds inherit only the same prefix of the child merge log.
        while record.review_mode in ("incremental", "gate_only_skip"):
            if record.frozen_objective_reviewed is not True or not 1 < record.round <= len(history):
                return False
            prior = history[record.round - 2]
            if (prior.round != record.round - 1 or prior.reviewed_sha != record.prior_reviewed_sha
                    or prior.contract_version != record.contract_version or prior.base_ref != record.base_ref
                    or prior.plan_sha256 != record.plan_sha256
                    or prior.merged_child_count != record.merged_child_count):
                return False
            if (record.review_mode == "gate_only_skip" or record.gate_only_refresh) and (
                prior.verdict != "PASS" or prior.intent_aligned is not True
            ):
                return False
            record = prior
        return (
            record.frozen_objective_reviewed is True
            and not record.gate_only_refresh
            and record.review_mode in ("trunk_final", "trunk_seam")
        )
    if not contract.plan or not contract.goal.strip():
        return record.frozen_objective_reviewed is True
    # A legacy dual-objective report attests only to the plan. Delta and sync
    # reports inherit their goal coverage from the last full child review.
    while record.review_mode in ("incremental", "gate_only_skip"):
        if record.frozen_objective_reviewed is not True or not 1 < record.round <= len(history):
            return False
        prior = history[record.round - 2]
        if (prior.round != record.round - 1 or prior.reviewed_sha != record.prior_reviewed_sha
                or prior.contract_version != record.contract_version or prior.base_ref != record.base_ref
                or prior.plan_sha256 != record.plan_sha256):
            return False
        record = prior
    return record.review_mode == "subbranch" and record.frozen_objective_reviewed is True


def _freeze(value: Any) -> Any:
    """Detach nested JSON data from its producer before sharing it."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


@dataclass(frozen=True)
class ReviewPreflightResult:
    ok: bool
    details: Mapping[str, Any]
    exit_code: int = 0
    reason: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", _freeze(self.details))

    def to_dict(self) -> dict[str, Any]:
        result = {"ok": self.ok, **_plain(self.details)}
        if not self.ok:
            result.update(exit_code=self.exit_code, reason=self.reason)
        return result


@dataclass(frozen=True)
class ReviewEnvelope:
    review_mode: ReviewMode
    branch: str
    head_sha: str
    base_ref: str
    base_sha: str
    diff_stat: str
    base_refresh_only: bool
    preflight_checks: ReviewPreflightResult
    objective: Mapping[str, Any]
    scope: Mapping[str, Any]
    multi_agent: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "objective", _freeze(self.objective))
        object.__setattr__(self, "scope", _freeze(self.scope))

    def to_dict(self) -> dict[str, Any]:
        return {**vars(self), "main_base_sha": self.base_sha, "preflight_checks": self.preflight_checks.to_dict(),
                "objective": _plain(self.objective), "scope": _plain(self.scope)}


@dataclass(frozen=True)
class ReviewOutcome:
    receipt: Mapping[str, Any]
    exit_code: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipt", _freeze(self.receipt))

    def to_dict(self) -> dict[str, Any]:
        return _plain(self.receipt)


class ReviewPort(Protocol):
    """Sole orchestration boundary for branch review preflight, mode routing, and archival."""

    def run_review(self, request: ReviewRequest) -> ReviewOutcome: ...
