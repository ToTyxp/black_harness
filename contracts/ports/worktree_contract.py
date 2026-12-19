"""Three-tier Git OCC lifecycle, 3-level <common_git>/bbx/ concurrency locks, and CoW sandbox contract."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Sequence, Tuple, get_args

from vocab import BbxError, BranchRef, CommitOid
from .guard_contract import BranchWorktreeStatus
from .runner_contract import StopConfirmation, TurnRequest, TurnResult

# Unidirectional three-tier lock hierarchy under <common_git>/bbx/ (resolved via git rev-parse --git-common-dir):
# 1. POLICY_LOCK_FILE -> 2. RUN_LOCKS_SUBDIR/<run_id>.lock -> 3. SLICE_LOCKS_SUBDIR/<run_id>__<slice_id>.lock
# All physical flocks are held only for millisecond metadata transitions and released before LLM/verify_cmd execution.
POLICY_LOCK_FILE = ".policy.lock"
RUN_LOCKS_SUBDIR = "runs"
SLICE_LOCKS_SUBDIR = "slices"
LEASES_SUBDIR = "leases"
JOBS_SUBDIR = "jobs"
REQUESTS_SUBDIR = "requests"
# Separate Git checkouts keep ordinary branch registration from reusing a delegation.
DELEGATION_WORKTREES_DIR = "delegations"
DEFAULT_WAIT_TIMEOUT_SEC = 240.0
LeaseState = Literal[
    "ACTIVE",
    "SUBMITTED",
    "ESCALATED",
    "ABSORBED",
    "UNKNOWN",
    "ABORTED",
]
OPEN_LEASE_STATES: frozenset[str] = frozenset({"ACTIVE", "SUBMITTED", "UNKNOWN"})
DelegationState = Literal["ACTIVE", "ABSORBED", "ESCALATED", "ABORTED"]
REVIEW_ARCHIVE_DIR = "bbx-reviews"
DEFAULT_COORDINATOR = "agy"
BRANCH_COORDINATORS = (DEFAULT_COORDINATOR, "codex")
DEFAULT_SLICE_MAX_ATTEMPTS = 1
DIRTY_PATHS_LIMIT = 20
VERIFY_TIMEOUT_SEC = 300
VERIFY_OUTPUT_TAIL_BYTES = 8192
STATUS_RUNS_LIMIT = 20
STATUS_GOAL_PREVIEW_CHARS = 160
STATUS_SLICE_PREVIEW_LIMIT = 20
AUTO_HEALABLE_REASONS: frozenset[str] = frozenset({
    "VERIFY_NONZERO_EXIT",
    "VERIFY_VACUOUS",
    "CLONE_DIRTY",
    "NO_COMMITS",
})

WorkerTurnCallable = Callable[[TurnRequest], TurnResult]
GitFenceCallable = Callable[[Path], None]
StopConfirmCallable = Callable[[Mapping[str, Any]], StopConfirmation]


@dataclass(frozen=True)
class ReadPin:
    path: str
    blob_oid: str = ""


@dataclass(frozen=True)
class DelegationLease:
    delegation_id: str
    parent_branch: str
    parent_instance_id: str
    parent_contract_version: int
    child_branch: str
    child_instance_id: str
    base_sha: str
    generation: int
    state: DelegationState
    write_scope: Tuple[str, ...]
    read_pins: Tuple[ReadPin, ...] = ()
    protect: Tuple[str, ...] = ()
    gate: str = ""
    goal: str = ""
    created_ts: float = 0.0
    updated_ts: float = 0.0
    frozen_draft_sha: Optional[str] = None
    dirty_paths: Tuple[str, ...] = ()
    merged_oid: Optional[str] = None
    takeover_oid: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class ScopeLease:
    lease_id: str
    request_id: str
    branch: str
    instance_id: str
    run_id: str
    slice_id: str
    generation: int
    state: LeaseState
    write_scope: Tuple[str, ...]
    read_pins: Tuple[ReadPin, ...] = ()
    attempt_id: str = ""
    created_ts: float = 0.0
    updated_ts: float = 0.0
    candidate_oid: Optional[str] = None
    manifest_sha256: Optional[str] = None
    job_pid: Optional[int] = None
    pool_instance_id: Optional[str] = None
    thread_id: Optional[str] = None
    turn_id: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class TicketBinding:
    request_id: str
    lease_id: str
    generation: int
    instance_id: str
    run_id: str
    slice_id: str
    attempt_id: str
    pool_instance_id: Optional[str] = None
    thread_id: Optional[str] = None
    turn_id: Optional[str] = None

    def __post_init__(self) -> None:
        ids = (self.request_id, self.lease_id, self.instance_id, self.run_id, self.slice_id, self.attempt_id)
        optional = (self.pool_instance_id, self.thread_id, self.turn_id)
        if (type(self.generation) is not int or self.generation < 1
                or any(not isinstance(key, str) or not key.strip() for key in ids)
                or any(key is not None and not isinstance(key, str) for key in optional)):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")


@dataclass(frozen=True)
class LeaseTicket:
    lease_id: str
    request_id: str
    branch: str
    instance_id: str
    run_id: str
    slice_id: str
    generation: int
    state: LeaseState
    attempt_id: str
    binding: TicketBinding

    def __post_init__(self) -> None:
        identity = ("request_id", "lease_id", "generation", "instance_id", "run_id", "slice_id", "attempt_id")
        if (not isinstance(self.binding, TicketBinding) or type(self.generation) is not int
                or not isinstance(self.branch, str) or not self.branch.strip()
                or self.state not in get_args(LeaseState)
                or any(getattr(self, key) != getattr(self.binding, key) for key in identity)):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")


@dataclass(frozen=True)
class SubmitResult:
    request_id: str
    run_id: str
    tickets: Tuple[LeaseTicket, ...]
    replayed: bool
    lease_index_warning: Optional[str] = None
    ok: Literal[True] = True

    def __post_init__(self) -> None:
        if (self.ok is not True or type(self.replayed) is not bool
                or (self.lease_index_warning is not None and not isinstance(self.lease_index_warning, str))
                or not isinstance(self.tickets, tuple) or not self.tickets):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")
        seen = set()
        for ticket in self.tickets:
            if (not isinstance(ticket, LeaseTicket) or ticket.request_id != self.request_id
                    or ticket.run_id != self.run_id or ticket.lease_id in seen):
                raise BbxError("submit", "INVALID_JOB_RECEIPT")
            seen.add(ticket.lease_id)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    exit_code: int
    command: str
    output_tail: str
    reason: str
    vacuous: bool
    matched_repo_paths: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (type(self.ok) is not bool or type(self.vacuous) is not bool or type(self.exit_code) is not int
                or not isinstance(self.matched_repo_paths, tuple)
                or not all(isinstance(path, str) for path in self.matched_repo_paths)):
            raise ValueError("Invalid verification result")


@dataclass(frozen=True)
class ObserverRun:
    run_id: str
    goal: str
    staged_slices: int
    total_slices: int
    last_event: str
    updated_at: str


@dataclass(frozen=True)
class ObserverMerge:
    merged_at: str
    verified_sha: Optional[CommitOid] = None
    target_ref: Optional[BranchRef] = None
    main_after: Optional[CommitOid] = None
    run_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ObserverLease:
    lease_id: str
    state: Literal["ACTIVE", "SUBMITTED", "UNKNOWN"]
    branch: str
    run_id: str
    slice_id: str
    generation: int


@dataclass(frozen=True)
class ObserverDelegation:
    delegation_id: str
    generation: int
    parent_branch: str
    child_branch: str
    state: DelegationState
    write_scope: Tuple[str, ...]
    frozen_draft_sha: Optional[CommitOid]
    merged_oid: Optional[CommitOid]
    takeover_oid: Optional[CommitOid]
    open_child_leases: int
    unknown_child_leases: int


@dataclass(frozen=True)
class ObserverWorktreeStatus:
    runs: Tuple[ObserverRun, ...] = ()
    merges: Tuple[ObserverMerge, ...] = ()
    leases: Tuple[ObserverLease, ...] = ()
    delegations: Tuple[ObserverDelegation, ...] = ()
    corrupt_runs: int = 0
    corrupt_merges: int = 0
    corrupt_delegations: int = 0
    repo_error: str = ""

    def __post_init__(self) -> None:
        # Exact row types exclude private records and subclasses carrying additional fields.
        for rows, kind in ((self.runs, ObserverRun), (self.merges, ObserverMerge),
                           (self.leases, ObserverLease), (self.delegations, ObserverDelegation)):
            if type(rows) is not tuple or any(type(row) is not kind for row in rows):
                raise TypeError(f"Expected a tuple of {kind.__name__}")
            for row in rows:
                for field in fields(kind):
                    value = getattr(row, field.name)
                    if value is None or type(value) in (str, int):
                        continue
                    if type(value) is not tuple or any(type(item) is not str for item in value):
                        raise TypeError(f"Invalid observer field {kind.__name__}.{field.name}")
        if type(self.repo_error) is not str or any(type(count) is not int or count < 0 for count in (
            self.corrupt_runs, self.corrupt_merges, self.corrupt_delegations,
        )):
            raise ValueError("Invalid observer diagnostics")


class WorkerBudgetPort(Protocol):
    """OCC owns each reservation until confirmed, released or charged as unknown."""

    def reserve_attempt(self, previous: str | None = None) -> str: ...

    def confirm_start(self, attempt_id: str) -> None: ...

    def settle(self, turn: TurnResult) -> TurnResult: ...


@dataclass(frozen=True)
class WorkerEvents:
    preflight: Callable[[str, str], str]
    finish: Callable[[str, TurnResult, float, str | None], str]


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
    effort: Optional[str] = None
    agy_session_dir: Optional[str] = None
    plan: Optional[str] = None
    prior_review: Optional[str] = None
    goal: str = ""


SLICE_SPEC_FIELDS = frozenset(field.name for field in fields(SliceSpec))


@dataclass(frozen=True)
class BranchContract:
    protect: Tuple[str, ...] = ()
    plan: Optional[str] = None
    goal: str = ""
    gate: str = ""
    agy_session_dir: Optional[str] = None
    base_ref: str = "refs/heads/main"
    frozen_model: Optional[str] = None
    max_effort: Optional[str] = None
    max_attempts: Optional[int] = None
    max_parallel: Optional[int] = None
    deadline_ts: Optional[float] = None
    delegation_id: Optional[str] = None
    delegation_depth: int = 0
    allowed_scope: Tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return bool(
            self.plan or self.goal or self.gate or self.protect or self.agy_session_dir
            or self.frozen_model or self.max_effort or self.max_attempts is not None
            or self.max_parallel is not None or self.deadline_ts is not None
            or self.delegation_id or self.delegation_depth or self.allowed_scope
        )


@dataclass(frozen=True)
class BranchReviewRecord:
    round: int
    contract_version: int
    reviewed_sha: CommitOid
    main_base_sha: CommitOid
    diff_stat: str
    out_path: str
    verdict: Literal["PASS", "ISSUES_FOUND"]
    intent_aligned: bool
    base_refresh_only: bool = False
    gate_only_refresh: bool = False
    frozen_objective_reviewed: bool = False
    plan_sha256: Optional[str] = None
    base_ref: BranchRef = BranchRef("refs/heads/main")
    parent_instance_id: Optional[str] = None
    parent_contract_version: Optional[int] = None
    parent_plan_sha256: Optional[str] = None
    prior_reviewed_sha: Optional[CommitOid] = None
    review_mode: Optional[str] = None
    merged_child_count: int = 0


@dataclass(frozen=True)
class MergedChildRecord:
    child_ref: BranchRef
    instance_id: str
    verified_sha: CommitOid
    parent_before: CommitOid
    parent_after: CommitOid
    review_passed: bool = False
    parent_contract_version: Optional[int] = None
    parent_plan_sha256: Optional[str] = None
    parent_instance_id: Optional[str] = None
    changed_files: Tuple[str, ...] = ()
    review_out_path: Optional[str] = None
    merge_parents: Tuple[CommitOid, ...] = ()


@dataclass(frozen=True)
class MergeTiming:
    child_gate_ms: int
    merge_construct_ms: int
    cas_checkout_ms: int


@dataclass(frozen=True)
class MergeReceipt:
    target_ref: BranchRef
    instance_id: str
    main_before: CommitOid
    main_after: CommitOid
    verified_sha: CommitOid
    run_ids: Tuple[str, ...]
    slice_dispositions: Mapping[str, Mapping[str, Literal["engine_landed", "coordinator_resolved"]]]
    dest_ref: BranchRef
    merge_record: str
    parent_instance_id: Optional[str] = None
    merged_child: Optional[MergedChildRecord] = None
    timing: Optional[MergeTiming] = None
    delegation_id: Optional[str] = None
    delegation_generation: Optional[int] = None
    takeover: Optional[bool] = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_ids, tuple) or not all(isinstance(run, str) for run in self.run_ids):
            raise TypeError("run_ids must be a tuple of run identifiers")
        object.__setattr__(self, "slice_dispositions", MappingProxyType({
            run: MappingProxyType(dict(slices)) for run, slices in self.slice_dispositions.items()
        }))


@dataclass(frozen=True)
class BranchInstanceSnapshot:
    target_ref: BranchRef
    instance_id: str
    contract_version: int = 1
    contract: BranchContract = BranchContract()
    reviews: Tuple[BranchReviewRecord, ...] = ()
    merged_verified_sha: Optional[CommitOid] = None
    merged_children: Tuple[MergedChildRecord, ...] = ()
    coordinator: str = DEFAULT_COORDINATOR
    gate_verified_sha: Optional[CommitOid] = None
    gate_verified_contract_version: Optional[int] = None


@dataclass(frozen=True)
class MergeConfirmation:
    repo: Path
    branch: str
    instance_id: str
    contract_version: int
    base_sha: CommitOid
    verified_sha: CommitOid
    diff_stat: str
    cleanup: bool


@dataclass(frozen=True)
class ReviewDiffCheck:
    conflict_markers: Tuple[str, ...] = ()
    whitespace_warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BranchReviewSnapshot:
    """Pinned Git facts and instance history for the review engine."""

    branch: str
    target_ref: BranchRef
    child_wt: Path
    sandbox_cwd: Path
    instance_id: str
    contract_version: int
    contract: BranchContract
    head_sha: CommitOid
    main_base_sha: CommitOid
    diff_stat: str
    prior_review: Optional[str]
    base_refresh_only: bool
    base_ref: BranchRef = BranchRef("refs/heads/main")
    changed_files: Tuple[str, ...] = ()
    diff_check: ReviewDiffCheck = ReviewDiffCheck()
    prior_reviewed_sha: Optional[CommitOid] = None
    incremental_changed_files: Tuple[str, ...] = ()
    incremental_ancestor_valid: bool = False
    zero_overlap_sync_proven: bool = False
    reviews: Tuple[BranchReviewRecord, ...] = ()
    has_direct_branch_runs: bool = False
    merged_children: Tuple[MergedChildRecord, ...] = ()
    merged_children_chain_valid: bool = False
    trunk_direct_commit_files: Tuple[str, ...] = ()
    plan_sha256: Optional[str] = None
    parent_objective: Optional[Tuple[str, int, Optional[str]]] = None
    merge_base_sha: Optional[CommitOid] = None
    prior_merge_base_sha: Optional[CommitOid] = None
    prior_covered_landings: Tuple[CommitOid, ...] = ()


class WorktreeOccPort(Protocol):
    """Owns .git/bbx/{runs,merges} crash-recoverable OCC state, step clones, and temporary-checkout verify_cmd."""

    def check_budget(self, contract: BranchContract, model: str | None, effort: str | None, attempts: int) -> None: ...

    def branch_configure(
        self, repo: Path, branch: str, contract: BranchContract, *, reset: bool = False,
        base_specified: Optional[bool] = None, coordinator: Optional[str] = None,
    ) -> BranchInstanceSnapshot: ...

    def active_branch(self, repo: Path, branch: str) -> BranchInstanceSnapshot:
        """Read one registered, unsealed delivery instance or raise BbxError."""
        ...

    def verified_delivery(
        self, repo: Path, snapshot: BranchInstanceSnapshot, verified_sha: str,
    ) -> Optional[BranchReviewRecord]:
        """Verify a clean delivery; trunks require a fresh appended review, sub-branches verify deterministic state."""
        ...

    def open_branch_review(self, repo: Path, branch: str) -> AbstractContextManager[BranchReviewSnapshot]: ...

    def verify_checkout(self, checkout: Path, command: str) -> Mapping[str, Any]:
        """Run an isolated gate and return matched_repo_paths collected before truncating output_tail."""
        ...

    def commit_branch_review(
        self, repo: Path, review: BranchReviewSnapshot, report: Mapping[str, Any], *,
        out: Optional[Path] = None, agy_session_dir: Optional[str] = None,
        validate_output: Optional[Callable[[Path, bool], None]] = None,
        gate_only_refresh: bool = False,
        frozen_objective_reviewed: bool = False,
        plan_sha256: Optional[str] = None,
        prior_reviewed_sha: Optional[CommitOid] = None,
        review_mode: Optional[str] = None,
    ) -> BranchReviewRecord:
        """Archive against the pinned tips and history. Gate-only refreshes require an explicit review mode."""
        ...

    def batch_init(
        self,
        repo: Path,
        *,
        branch: str,
        goal: str = "",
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
        max_attempts: int = DEFAULT_SLICE_MAX_ATTEMPTS,
        fresh_session: bool = False,
        rebase_target: bool = False,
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
        handoff: bool = False,
    ) -> Mapping[str, Any]: ...

    def merge_main(
        self,
        repo: Path,
        branch: str,
        verified_sha: str,
        *,
        cleanup: bool = False,
        confirm: Optional[Callable[[MergeConfirmation], bool]] = None,
    ) -> Mapping[str, Any]: ...

    def merge_branch(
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

    def resolve_child_worktree(self, repo: Path, branch: str) -> Optional[BranchWorktreeStatus]: ...

    def run_matches_branch(
        self,
        repo: Path,
        run_id: str,
        branch: str,
        required_protect: Tuple[str, ...] = (),
        *,
        slice_patch: Optional[Tuple[str, Mapping[str, Any]]] = None,
    ) -> bool: ...

    def gc(self, repo: Path, *, apply: bool = False) -> Mapping[str, Any]: ...

    def create_cow_sandbox(self, repo: Path) -> AbstractContextManager[Path]: ...

    def open_delegation(
        self,
        repo: Path,
        *,
        branch: str,
        deputy_id: str,
        allow: Sequence[str],
        goal: str,
        gate: str,
        read_pins: Sequence[str] = (),
        protect: Sequence[str] = (),
        max_attempts: Optional[int] = None,
        max_parallel: Optional[int] = None,
        deadline_ts: Optional[float] = None,
        max_effort: Optional[str] = None,
    ) -> Mapping[str, Any]: ...

    def shrink_delegation(
        self, repo: Path, *, branch: str, allow: Sequence[str],
    ) -> Mapping[str, Any]: ...

    def escalate_delegation(
        self, repo: Path, *, branch: str, reason: str = "",
        confirm_stopped: Optional[StopConfirmCallable] = None,
    ) -> Mapping[str, Any]: ...

    def takeover_delegation(
        self, repo: Path, *, branch: str, draft_sha: str,
    ) -> Mapping[str, Any]: ...

    def abort_delegation(
        self, repo: Path, *, branch: str, reason: str = "",
        confirm_stopped: Optional[StopConfirmCallable] = None,
    ) -> Mapping[str, Any]: ...

    def list_delegations(self, repo: Path, branch: str) -> Tuple[DelegationLease, ...]: ...

    def submit(
        self,
        repo: Path,
        *,
        branch: str,
        request_id: str,
        slices: Sequence[Mapping[str, Any]],
        run_id: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        max_attempts: Optional[int] = None,
        default_verify_cmd: Optional[str] = None,
        agy_session_dir: Optional[str] = None,
    ) -> Mapping[str, Any]: ...

    def wait_any(
        self,
        repo: Path,
        *,
        branch: str,
        lease_ids: Sequence[str] = (),
        timeout_sec: float = DEFAULT_WAIT_TIMEOUT_SEC,
    ) -> Mapping[str, Any]: ...

    def abort_lease(
        self,
        repo: Path,
        *,
        branch: str,
        lease_id: str,
        reason: str = "",
        confirm_stopped: Optional[StopConfirmCallable] = None,
    ) -> Mapping[str, Any]: ...

    def open_leases(self, repo: Path, branch: str) -> Tuple[ScopeLease, ...]: ...

    def run_job(self, repo: Path, *, lease_id: str, generation: int) -> Mapping[str, Any]: ...

    def worker_request_id(self, request: TurnRequest) -> str: ...

    def observer_status(
        self,
        repo: Optional[Path],
        *,
        limit: int = STATUS_RUNS_LIMIT,
    ) -> Mapping[str, Any]:
        """Return a lock-free, redacted run/merge/lease summary with per-file corrupt counts."""
        ...
