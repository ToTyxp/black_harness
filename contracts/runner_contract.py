"""Headless Codex warm-pool turn contract and side-effect-free live pool telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Tuple

from .guard_contract import RpcApprovalDecision, RpcApprovalRequest

SandboxMode = Literal["readonly", "cow", "worktree"]

ApprovalHandler = Callable[[RpcApprovalRequest], RpcApprovalDecision]
SeatbeltDenyLookup = Callable[[Optional[Path]], frozenset[str]]

WORKER_RECEIPT_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {"type": "string", "enum": ["completed", "blocked", "failed"]},
        "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass(frozen=True)
class TurnRequest:
    cwd: str
    repo: str
    prompt: str
    sandbox: SandboxMode = "readonly"
    tier: str = "sol"
    model: Optional[str] = None
    effort: Optional[str] = None
    instructions: Optional[str] = None
    output_schema: Optional[Mapping[str, Any]] = None
    session_id: Optional[str] = None
    compaction_extensions: int = 0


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
    compaction_exhausted: bool = False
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
