"""Append-only cross-workspace fact ledger contract and zero-path outbound allowlist projection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Tuple

from vocab import EventId

VALID_COMPONENTS = frozenset({
    "runtime_hook",
    "bbx_cli",
    "codex_runner",
    "worktree_occ",
    "security_guard",
    "other",
})

VALID_ACTIONS = frozenset({
    "pre_tool_deny",
    "pre_tool_ask",
    "pre_tool_force_ask",
    "post_tool_bbx",
    "stop_check",
    "turn_preflight",
    "turn_complete",
    "turn_failed",
    "verify_failed",
    "work",
    "run_batch",
    "land_batch",
    "merge_main",
    "probe",
    "other_tool",
})

VALID_ANOMALY_TYPES = frozenset({
    "NONE",
    "SUBAGENT_GUARD_DENY",
    "HOOK_FAIL_CLOSED",
    "PROXY_PREFLIGHT_FAIL",
    "POOL_UNAVAILABLE",
    "TURN_EXEC_ERROR",
    "TURN_TIMEOUT",
    "TURN_LOOP_BREAKER",
    "VERIFY_CMD_FAILED",
    "GIT_FENCE_DENY",
    "MERGE_CONFLICT_OR_DRIFT",
    "TOOL_EXEC_ERROR",
})


@dataclass(frozen=True)
class FactEventInput:
    component: str
    action: str
    exit_code: int
    is_anomaly: bool = False
    anomaly_type: str = "NONE"
    workspace: str = ""
    repo: str = ""
    conversation_id: str = ""
    transcript_path: str = ""
    raw_diag: str = ""
    duration_ms: int = 0
    metrics: Optional[Mapping[str, Any]] = None
    preflight_event_id: Optional[str] = None
    merge_telemetry: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class LedgerStatsSummary:
    total_events: int
    anomaly_count: int
    recent_anomalies: Tuple[Mapping[str, Any], ...] = ()
    avg_tok_per_sec: Optional[float] = None
    cache_hit_rate: Optional[float] = None


@dataclass(frozen=True)
class SessionPointerRecord:
    event_id: str
    ts: str
    repo_hash: str
    action: str
    workspace: str
    repo: str
    conversation_id: str
    transcript_path: str
    artifact_dir: str = ""


@dataclass(frozen=True)
class LocalAnomalyRecord:
    event_id: str
    ts: str
    ts_minute: str
    repo_hash: str
    component: str
    action: str
    exit_code: int
    anomaly_type: str
    raw_diag: str = ""


class FactLedgerPort(Protocol):
    """Owns 0700/0600 events/*.jsonl persistence and path-free outbound allowlist projection."""

    def append_event(self, event: FactEventInput) -> EventId: ...

    def has_preflight_event(self, preflight_event_id: str) -> bool: ...

    def summarize_recent(self, *, workspace: str = "", limit: int = 50) -> LedgerStatsSummary: ...

    def current_tail_cursor(self) -> str: ...

    def read_outbound_allowlist_batch(
        self,
        *,
        since_cursor: str = "",
        limit: int = 200,
    ) -> Tuple[Tuple[Mapping[str, Any], ...], str]: ...

    def read_local_session_pointers(
        self,
        *,
        repo_hash: str = "",
        since_cursor: str = "",
        limit: int = 200,
    ) -> Tuple[Tuple[SessionPointerRecord, ...], str]: ...

    def read_local_anomaly_events(
        self,
        *,
        repo_hash: str = "",
        since_cursor: str = "",
        limit: int = 200,
    ) -> Tuple[Tuple[LocalAnomalyRecord, ...], str]: ...

    def prune_expired(self, *, retention_days: int = 30) -> int: ...
