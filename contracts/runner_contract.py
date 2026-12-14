"""Headless Codex warm-pool turn contract and side-effect-free live pool telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Tuple

from .guard_contract import RpcApprovalDecision, RpcApprovalRequest

SandboxMode = Literal["readonly", "cow", "worktree"]

ApprovalHandler = Callable[[RpcApprovalRequest], RpcApprovalDecision]
SeatbeltDenyLookup = Callable[[Optional[Path]], frozenset[str]]
CancelCheck = Callable[[], bool]

DEFAULT_TURN_TIMEOUT_SEC = 600.0
MODEL_CATALOG_TIMEOUT_SEC = 10.0
MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC = 1.5
MODEL_CATALOG_RETRY_COOLDOWN_SEC = 15.0
MODEL_CATALOG_REFRESH_TTL_SEC = 120.0
SERVICE_TIER_FALLBACK_TTL_SEC = 120.0
MAX_CONSECUTIVE_CMD_FAILURES = 4
MAX_CONSECUTIVE_APPROVAL_DENIALS = 3
VALID_REASONING_EFFORTS: Tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
WORKER_REASONING_EFFORTS: Tuple[str, ...] = ("low", "medium", "high")
DEFAULT_WORKER_EFFORT: str = "medium"
AUTO_ESCALATE_MAX_EFFORT: str = WORKER_REASONING_EFFORTS[-1]
VALID_SERVICE_TIERS: Tuple[str, ...] = ("ultrafast", "fast", "default", "flex")
DEFAULT_SERVICE_TIER_PREFERENCE: Tuple[str, ...] = ("ultrafast", "fast")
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
    """Validate an optional explicit worker effort; returns normalized value or None when blank."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("effort must be a reasoning effort")
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned not in WORKER_REASONING_EFFORTS:
        raise ValueError(
            f"Invalid worker reasoning effort: {raw} (expected one of {', '.join(WORKER_REASONING_EFFORTS)})"
        )
    return cleaned


def resolve_worker_effort(explicit: Optional[str] = None, spec_effort: Optional[str] = None) -> str:
    """Single entry point resolving effective worker effort from explicit override, spec, or default."""
    return validate_worker_effort(explicit) or validate_worker_effort(spec_effort) or DEFAULT_WORKER_EFFORT


def escalate_effort(
    effective_effort: Optional[str],
    *,
    max_effort: str = AUTO_ESCALATE_MAX_EFFORT,
) -> str:
    """Monotonically escalate worker reasoning effort by one tier, capped at max_effort."""
    cap = max_effort if max_effort in VALID_REASONING_EFFORTS else AUTO_ESCALATE_MAX_EFFORT
    cap_idx = VALID_REASONING_EFFORTS.index(cap)
    cleaned = (effective_effort or "").strip().lower()
    if cleaned in VALID_REASONING_EFFORTS:
        idx = VALID_REASONING_EFFORTS.index(cleaned)
        return VALID_REASONING_EFFORTS[min(idx + 1, cap_idx)]
    default_idx = VALID_REASONING_EFFORTS.index(DEFAULT_WORKER_EFFORT)
    return VALID_REASONING_EFFORTS[min(default_idx + 1, cap_idx)]

WORKER_RECEIPT_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {
            "type": "string",
            "enum": ["completed", "blocked", "failed"],
            "description": "completed after committing clean changes passing focused checks; blocked if an external dependency or environment limit prevents verification; failed otherwise.",
        },
        "summary": {
            "type": "string",
            "description": "Concise summary of committed SHA, changed files, focused checks run (host executes authoritative verify_cmd), or blocking error.",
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
    model: Optional[str] = None
    effort: Optional[str] = None
    instructions: Optional[str] = None
    output_schema: Optional[Mapping[str, Any]] = None
    session_id: Optional[str] = None
    multi_agent: bool = False
    timeout_sec: Optional[float] = None
    cancel_check: Optional[CancelCheck] = None
    service_tier: Optional[str] = None


@dataclass(frozen=True)
class TurnResult:
    ok: bool
    exit_code: int
    session_id: Optional[str] = None
    worker_state: Optional[str] = None
    summary: str = ""
    assumptions: Tuple[str, ...] = ()
    raw_text: str = ""
    phase: str = "turn"
    reason: str = ""
    detail: str = ""
    can_retry_salvage: bool = False
    metrics: Mapping[str, Any] = field(default_factory=dict)
    preflight_event_id: Optional[str] = None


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


@dataclass(frozen=True)
class ProbeSnapshot:
    ok: bool
    proxy_ok: bool
    codex_bin: str = ""
    pool: Optional[PoolLiveSnapshot] = None
    detail: str = ""


class CodexRunnerPort(Protocol):
    """Headless warm-pool execution substrate with zero orchestration prompt coupling."""

    def run_turn(self, req: TurnRequest) -> TurnResult: ...

    def read_pool_live_status(self) -> PoolLiveSnapshot: ...

    def probe(self) -> ProbeSnapshot: ...

    def drain_pool(self, timeout_sec: float = 30.0) -> bool: ...
