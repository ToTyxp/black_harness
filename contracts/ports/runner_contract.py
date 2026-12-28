"""Headless Codex warm-pool turn contract and side-effect-free live pool telemetry."""

from __future__ import annotations

import os
import re
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Callable, Literal, Mapping, Optional, Protocol, Tuple, cast, get_type_hints

from contracts.policies.guard_policy import SandboxMode, TurnRole
from contracts.policies.model_policy import (
    AUTO_ESCALATE_MAX_EFFORT, escalate_role_effort, resolve_role_turn_policy, validate_role_effort,
)
from contracts.primitives.batch_edits import BatchEdit, ContextRead, batch_edit_item_schema, validate_batch_edits
from .guard_contract import RpcApprovalDecision, RpcApprovalRequest, TurnSandboxPolicy, TurnSandboxRequest

ApprovalHandler = Callable[[RpcApprovalRequest], RpcApprovalDecision]
SeatbeltDenyLookup = Callable[[Optional[Path]], frozenset[str]]
TurnSandboxResolver = Callable[[TurnSandboxRequest], TurnSandboxPolicy]
CancelCheck = Callable[[], bool]
turn_cancel_check = ContextVar[Optional[CancelCheck]]("turn_cancel_check", default=None)

CODEX_HOME_MAX_LOG_DB_BYTES = 128 * 1024 * 1024
JOB_HOST_GO_TIMEOUT_SEC = 15.0
RUNNER_AUTHORITY_PROTOCOL = 2
POOL_STARTUP_TIMEOUT_SEC = 25.0
MODEL_CATALOG_RETRY_COOLDOWN_SEC = 15.0
MODEL_CATALOG_REFRESH_TTL_SEC = 120.0
SERVICE_TIER_FALLBACK_TTL_SEC = 120.0
MAX_CONSECUTIVE_CMD_FAILURES = 4
MAX_CONSECUTIVE_APPROVAL_DENIALS = 3
VALID_DELIVERABLE_OPS: Tuple[str, ...] = ("add", "modify", "delete", "rename")
VALID_TOOL_KINDS: frozenset[str] = frozenset({
    "commandExecution",
    "fileChange",
    "collabAgentToolCall",
    "mcpToolCall",
    "webSearch",
    "other",
    "none",
})


def validate_worker_effort(raw: Optional[str]) -> Optional[str]:
    """Validate and normalize a supplied slice effort."""
    return validate_role_effort("worker", raw)


def resolve_worker_effort(explicit: Optional[str] = None, spec_effort: Optional[str] = None) -> str:
    policy = resolve_role_turn_policy("worker", effort=explicit, spec_effort=spec_effort)
    return cast(str, policy.effort)


def escalate_effort(
    effective_effort: Optional[str],
    *,
    max_effort: str = AUTO_ESCALATE_MAX_EFFORT,
) -> str:
    """Monotonically escalate worker reasoning effort by one tier, capped at max_effort."""
    return escalate_role_effort("worker", effective_effort, max_effort=max_effort)


@dataclass(frozen=True)
class DeliverableItem:
    path: str
    op: Literal["add", "modify", "delete", "rename"]
    from_path: Optional[str] = None


def next_attempt_id(base_id: str, started_count: int) -> str:
    """Number tier retries from the original opaque budget ID."""
    if not isinstance(base_id, str) or not base_id.strip() or type(started_count) is not int or started_count < 0:
        raise ValueError("Invalid attempt identity or count")
    return base_id if started_count == 0 else f"{base_id}:{started_count + 1}"


@dataclass(frozen=True)
class BudgetEnvelope:
    frozen_model: Optional[str] = None
    max_effort: str = AUTO_ESCALATE_MAX_EFFORT
    max_attempts: int = 1
    max_parallel: int = 1
    deadline_ts: Optional[float] = None
    attempt_id: str = ""


def _validate_rel_posix_path(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} must be a non-empty relative path")
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise ValueError(f"{field_name} must be a repository-relative POSIX path: {raw!r}")
    pure = PurePosixPath(raw)
    if not pure.parts or any(part in ("", ".", "..") for part in pure.parts):
        raise ValueError(f"{field_name} contains invalid path segment: {raw!r}")
    normalized = pure.as_posix()
    if normalized != raw:
        raise ValueError(f"{field_name} must be normalized relative POSIX path: {raw!r}")
    return normalized


def parse_deliverables(raw: Any, *, allow_empty: bool = False) -> Tuple[DeliverableItem, ...]:
    """Validate and normalize structured worker deliverable entries."""
    if not isinstance(raw, list):
        raise ValueError("deliverables must be a list of deliverable objects")
    if not raw and not allow_empty:
        raise ValueError("deliverables must be a non-empty list")
    items: list[DeliverableItem] = []
    seen_paths: set[str] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f"deliverables[{idx}] must be an object")
        op = entry.get("op")
        if not isinstance(op, str) or op not in VALID_DELIVERABLE_OPS:
            raise ValueError(f"deliverables[{idx}].op must be one of {', '.join(VALID_DELIVERABLE_OPS)}")
        if entry.keys() - {"path", "op", "from_path"} or (op != "rename" and entry.get("from_path") is not None):
            raise ValueError(f"deliverables[{idx}] has invalid keys for op={op}")
        path = _validate_rel_posix_path(entry.get("path"), f"deliverables[{idx}].path")
        from_path: Optional[str] = None
        if op == "rename":
            from_path = _validate_rel_posix_path(entry.get("from_path"), f"deliverables[{idx}].from_path")
            if from_path == path:
                raise ValueError(f"deliverables[{idx}].from_path must differ from path")
        if path in seen_paths:
            raise ValueError(f"deliverables contains duplicate path: {path}")
        seen_paths.add(path)
        items.append(DeliverableItem(path=path, op=op, from_path=from_path))  # type: ignore[arg-type]
    return tuple(items)


WORKER_RECEIPT_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions", "edits", "reads"],
    "properties": {
        "state": {
            "type": "string",
            "enum": ["completed", "need_context", "blocked", "failed"],
            "description": "Return edits for completed, reads for need_context, both empty for blocked or failed.",
        },
        "summary": {
            "type": "string",
            "description": "Summarize edits, missing context or blockers. The host runs verification.",
        },
        "edits": {
            "type": "array",
            "description": "Nonempty only for completed. Use null for unused fields.",
            "items": batch_edit_item_schema(require_all=True),
        },
        "reads": {
            "type": "array",
            "description": "Nonempty only for need_context. Request inclusive one-based lines from the base tree.",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["path", "start_line", "end_line"],
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
            },
        },
        "assumptions": {
            "type": "array",
            "description": "Material assumptions made while implementing this slice; empty array if none.",
            "items": {"type": "string"},
        },
    },
}


@dataclass(frozen=True)
class TurnRequest:
    cwd: str
    repo: str
    prompt: str
    sandbox: SandboxMode = "readonly"
    role: TurnRole = field(default="exec", kw_only=True)
    model: Optional[str] = None
    effort: Optional[str] = None
    instructions: Optional[str] = None
    output_schema: Optional[Mapping[str, Any]] = None
    session_id: Optional[str] = None
    multi_agent: bool = False
    timeout_sec: Optional[float] = None
    cancel_check: Optional[CancelCheck] = field(default_factory=turn_cancel_check.get)
    service_tier: Optional[str] = None
    budget: Optional[BudgetEnvelope] = None
    lease_id: Optional[str] = field(default=None, kw_only=True)
    generation: Optional[int] = field(default=None, kw_only=True)
    expected_pool_instance_id: Optional[str] = field(default=None, kw_only=True)
    # Each request (including resume) carries its first reservation. A started retry
    # requires the durable owner to exchange the previous ID for a fresh reservation.
    reserve_attempt: Optional[Callable[[str], str]] = None
    confirm_start: Optional[Callable[[str], None]] = None
    # A leased start publishes its stop identity before confirming the budget charge.
    on_pool_binding: Optional[Callable[[PoolBinding], None]] = None


@dataclass(frozen=True)
class PoolBinding:
    pool_instance_id: str
    thread_id: Optional[str] = None
    turn_id: Optional[str] = None
    lease_id: str = ""
    generation: int = 1


def runner_authority_for(config_dir: Path) -> dict[str, int | str]:
    """Bind a persisted worker attempt to the pool's canonical configuration directory."""
    return {
        "protocol": RUNNER_AUTHORITY_PROTOCOL,
        "config_dir_sha256": sha256(os.fsencode(config_dir.resolve())).hexdigest(),
    }


@dataclass(frozen=True)
class AttemptIdentity:
    request_id: str
    attempt_id: str
    lease_id: str
    generation: int

    def __post_init__(self) -> None:
        if (type(self.generation) is not int or self.generation < 1
                or not all(isinstance(key, str) and key.strip()
                           for key in (self.request_id, self.attempt_id, self.lease_id))):
            raise ValueError("Invalid leased attempt identity")


@dataclass(frozen=True)
class StopConfirmation:
    confirmed: bool
    reason: str = ""
    pool_instance_id: Optional[str] = None
    thread_id: Optional[str] = None
    turn_id: Optional[str] = None
    unstarted: Optional[AttemptIdentity] = None

    def proves_unstarted(self, identity: AttemptIdentity) -> bool:
        return (self.confirmed is True and self.reason == "not_started"
                and isinstance(self.pool_instance_id, str) and bool(self.pool_instance_id.strip())
                and self.thread_id is None and self.turn_id is None and self.unstarted == identity)


@dataclass(frozen=True)
class TurnResult:
    ok: bool
    exit_code: int
    session_id: Optional[str] = None
    worker_state: Optional[str] = None
    summary: str = ""
    assumptions: Tuple[str, ...] = ()
    edits: Tuple[BatchEdit, ...] = ()
    reads: Tuple[ContextRead, ...] = ()
    raw_text: str = ""
    phase: str = "turn"
    reason: str = ""
    detail: str = ""
    can_retry_salvage: bool = False
    metrics: Mapping[str, Any] = field(default_factory=dict)
    preflight_event_id: Optional[str] = None
    started_attempt_ids: Tuple[str, ...] = ()
    # Missing final evidence keeps the last authorization charged.
    start_unknown: bool = False
    pool_instance_id: Optional[str] = None
    turn_id: Optional[str] = None
    pool_exited: bool = False
    stop_unconfirmed: bool = False

    @property
    def can_release_checkout(self) -> bool:
        return not (self.stop_unconfirmed or self.pool_exited or self.start_unknown)

    def __post_init__(self) -> None:
        validate_batch_edits(self.edits)
        if not isinstance(self.reads, tuple) or not all(isinstance(item, ContextRead) for item in self.reads):
            raise ValueError("Turn reads must be a tuple of ContextRead values")
        if self.stop_unconfirmed and self.can_retry_salvage:
            object.__setattr__(self, "can_retry_salvage", False)


Identifier = Annotated[str, "identifier"]
Count = Annotated[int, "count"]
Rate = Annotated[float, "rate"]
Ratio = Annotated[float, "ratio"]

IDENTIFIER_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}"


def _live_scalar(kind, value: object) -> bool:
    if kind == Optional[Identifier]:
        return type(value) is str and re.fullmatch(IDENTIFIER_PATTERN, value) is not None
    if kind == Optional[Count]:
        return type(value) is int and 0 <= value < 2**53
    if kind in (Optional[Rate], Optional[Ratio]):
        return (type(value) in (int, float) and 0 <= value <= sys.float_info.max
                and (kind != Optional[Ratio] or value <= 1))
    raise TypeError(f"Unsupported live scalar {kind}")


@dataclass(frozen=True)
class LiveTurnPublic:
    session_id: Optional[Identifier] = None
    turn_id: Optional[Identifier] = None
    step_count: Optional[Count] = None
    elapsed_sec: Optional[Rate] = None
    last_tool_kind: Optional[Identifier] = None
    effort: Optional[Identifier] = None
    subagent_spawns: Optional[Count] = None
    tok_per_sec: Optional[Rate] = None

    @classmethod
    def from_mapping(cls, row: Mapping[str, object]) -> Optional[LiveTurnPublic]:
        values = {name: value for name, kind in get_type_hints(cls, include_extras=True).items()
                  if _live_scalar(kind, value := row.get(name))}
        return cls(**values) if values else None


@dataclass(frozen=True)
class PoolLivePublic:
    """Public pool observation without process, checkout or private binding data.

    active_turns counts all active turns. live_turns contains only rows with
    publishable fields. Throughput is tokens per second and cache hits are a
    fraction in [0, 1]. Missing measurements are None.
    """

    running: bool
    stopping: bool = False
    active_turns: Count = 0
    live_turns: Tuple[LiveTurnPublic, ...] = ()
    recent_tok_per_sec: Optional[Rate] = None
    cache_hit_rate: Optional[Ratio] = None

    def __post_init__(self) -> None:
        if (type(self.running) is not bool or type(self.stopping) is not bool
                or not _live_scalar(Optional[Count], self.active_turns)
                or type(self.live_turns) is not tuple
                or any(type(turn) is not LiveTurnPublic for turn in self.live_turns)
                or (self.recent_tok_per_sec is not None and not _live_scalar(Optional[Rate], self.recent_tok_per_sec))
                or (self.cache_hit_rate is not None and not _live_scalar(Optional[Ratio], self.cache_hit_rate))):
            raise ValueError("Invalid public pool status")


@dataclass(frozen=True)
class PoolLiveSnapshot:
    running: bool
    stopping: bool = False
    pid: Optional[int] = None
    snapshot_root: str = ""
    active_turns: int = 0
    live_turns: Tuple[Mapping[str, Any], ...] = ()
    recent_tok_per_sec: Optional[float] = None
    cache_hit_rate: Optional[float] = None
    reachable: bool = True
    error: str = ""
    pool_instance_id: Optional[str] = None

    def to_public(self) -> PoolLivePublic:
        turns = tuple(turn for row in self.live_turns if isinstance(row, Mapping)
                      if (turn := LiveTurnPublic.from_mapping(row)) is not None)
        return PoolLivePublic(
            running=self.running, stopping=self.stopping, active_turns=self.active_turns,
            live_turns=turns, recent_tok_per_sec=self.recent_tok_per_sec, cache_hit_rate=self.cache_hit_rate,
        )


@dataclass(frozen=True)
class ProbeSnapshot:
    ok: bool
    proxy_ok: bool
    codex_bin: str = ""
    pool: Optional[PoolLiveSnapshot] = None
    detail: str = ""


class CodexRunnerPort(Protocol):
    """Headless warm-pool execution substrate with zero orchestration prompt coupling."""

    def run_turn(self, req: TurnRequest, *, request_id: Optional[str] = None) -> TurnResult: ...

    def read_pool_live_status(self) -> PoolLiveSnapshot: ...

    def probe(self) -> ProbeSnapshot: ...

    def active_cow_paths(self) -> Optional[Tuple[str, ...]]:
        """Return active checkout paths or None when all sandboxes must be retained."""
        ...

    def gc(self, *, apply: bool = False) -> Mapping[str, Any]: ...

    def drain_pool(self, timeout_sec: float = 30.0) -> bool: ...

    def drain_under_launch_lock(self, swap_fn: Callable[[], None], timeout_sec: float) -> None:
        """Exclude pool launches through the swap, raising without swapping if draining fails."""
        ...

    def confirm_turn_stopped(
        self,
        *,
        pool_instance_id: str,
        lease_id: str,
        generation: int,
        thread_id: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> StopConfirmation: ...

    def recorded_stop(
        self,
        request_id: str,
        attempt_id: str,
        lease_id: str,
        generation: int,
        pool: Optional[str],
        thread: Optional[str],
        turn: Optional[str],
    ) -> StopConfirmation: ...

    def interrupt_turn(
        self,
        *,
        pool_instance_id: Optional[str] = None,
        lease_id: str,
        generation: int,
        thread_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        request_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        allow_unstarted_fence: bool = False,
    ) -> StopConfirmation: ...

    def fence_offline_unstarted(self, identity: AttemptIdentity) -> StopConfirmation:
        """Fence an unstarted attempt while holding the launch, pool and app locks."""
        ...
