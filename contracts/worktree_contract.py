"""Three-tier Git OCC lifecycle, 3-level <common_git>/bbx/ concurrency locks, and CoW sandbox contract."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, Tuple

from vocab import BranchRef, CommitOid
from .runner_contract import TurnRequest, TurnResult

# Three-tier lock hierarchy under <common_git>/bbx/ (resolved via git rev-parse --git-common-dir):
# 1. POLICY_LOCK_FILE: short-lived ref/worktree registration critical section
# 2. RUN_LOCKS_SUBDIR/<run_id>.lock: batch-init / update-spec / land-batch critical section
# 3. SLICE_LOCKS_SUBDIR/<run_id>__<slice_id>.lock: long-lived per-slice run/reverify/stage/recast lock
POLICY_LOCK_FILE = ".policy.lock"
RUN_LOCKS_SUBDIR = "runs"
SLICE_LOCKS_SUBDIR = "slices"

WorkerTurnCallable = Callable[[TurnRequest], TurnResult]
GitFenceCallable = Callable[[Path], None]


@dataclass(frozen=True)
class SliceScope:
    allowed: Tuple[str, ...] = ()
    protected: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SliceSpec:
    intent: str
    verify_cmd: str
    scope: SliceScope = SliceScope()
    context_refs: Tuple[str, ...] = ()
    disambiguation: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ChildWorktreeInfo:
    child_wt: str
    branch: str
    target_ref: BranchRef
    base_sha: CommitOid
    instance_id: str


class WorktreeOccPort(Protocol):
    """Owns .git/bbx/{runs,merges} crash-recoverable OCC state, step clones, and temporary-checkout verify_cmd."""

    def child_create(self, repo: Path, branch: str) -> ChildWorktreeInfo: ...

    def batch_init(
        self,
        repo: Path,
        *,
        branch: str,
        goal: str,
        slices: Sequence[Mapping[str, Any]],
        run_id: Optional[str] = None,
    ) -> Mapping[str, Any]: ...

    def run_slice(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        *,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        auto_stage: bool = False,
        continue_turn: bool = False,
        note: str = "",
        findings: Optional[str] = None,
        expect_round: Optional[int] = None,
    ) -> Mapping[str, Any]: ...

    def reverify_slice(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        *,
        auto_stage: bool = False,
        expect_round: Optional[int] = None,
        note: str = "",
    ) -> Mapping[str, Any]: ...

    def update_spec(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        *,
        patch: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...

    def stage_slice(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        *,
        cleanup: bool = False,
    ) -> Mapping[str, Any]: ...

    def recast_slice(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        *,
        reason: str = "",
    ) -> Mapping[str, Any]: ...

    def land_batch(
        self,
        repo: Path,
        run_id: str,
        *,
        cleanup: bool = False,
    ) -> Mapping[str, Any]: ...

    def merge_main(
        self,
        repo: Path,
        branch: str,
        verified_sha: str,
        *,
        cleanup: bool = False,
    ) -> Mapping[str, Any]: ...

    def status(
        self,
        repo: Path,
        run_id: Optional[str] = None,
        slice_id: Optional[str] = None,
    ) -> Mapping[str, Any]: ...

    def matches_slice_worktree(
        self,
        repo: Path,
        run_id: str,
        slice_id: str,
        worktree: Path,
    ) -> bool: ...

    def gc(self, repo: Path, *, apply: bool = False) -> Mapping[str, Any]: ...

    def create_cow_sandbox(self, repo: Path) -> AbstractContextManager[Path]: ...
