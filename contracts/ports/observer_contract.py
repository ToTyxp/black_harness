"""Frozen public projections shared by status producers and the observer sidecar."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, fields
from typing import Annotated, Literal, Mapping, Optional, Tuple, get_type_hints

Identifier = Annotated[str, "identifier"]
BranchName = Annotated[str, "branch"]
Count = Annotated[int, "count"]
PositiveCount = Annotated[int, "positive_count"]
Rate = Annotated[float, "rate"]
Ratio = Annotated[float, "ratio"]
SignedInt = Annotated[int, "signed_int"]
IsoTimestamp = Annotated[str, "iso_timestamp"]
SHORT_TEXT_MAX_CHARS = 4096  # UTF-16 code units, matching JavaScript string length.
ShortText = Annotated[str, "short_text"]

DelegationState = Literal["ACTIVE", "ABSORBED", "ESCALATED", "ABORTED"]


@dataclass(frozen=True)
class ObserverRun:
    run_id: Identifier
    goal: ShortText
    staged_slices: Count
    total_slices: Count
    last_event: Identifier
    updated_at: IsoTimestamp


@dataclass(frozen=True)
class ObserverMerge:
    merged_at: IsoTimestamp
    verified_sha: Optional[Identifier] = None
    target_ref: Optional[BranchName] = None
    main_after: Optional[Identifier] = None
    run_ids: Tuple[Identifier, ...] = ()


@dataclass(frozen=True)
class ObserverLease:
    lease_id: Identifier
    state: Literal["ACTIVE", "SUBMITTED", "UNKNOWN"]
    branch: BranchName
    run_id: Identifier
    slice_id: Identifier
    generation: PositiveCount


@dataclass(frozen=True)
class ObserverDelegation:
    delegation_id: Identifier
    generation: PositiveCount
    parent_branch: BranchName
    child_branch: BranchName
    state: DelegationState
    write_scope: Tuple[ShortText, ...]
    frozen_draft_sha: Optional[Identifier]
    merged_oid: Optional[Identifier]
    takeover_oid: Optional[Identifier]
    open_child_leases: Count
    unknown_child_leases: Count


@dataclass(frozen=True)
class ObserverWorktreeStatus:
    runs: Tuple[ObserverRun, ...] = ()
    merges: Tuple[ObserverMerge, ...] = ()
    leases: Tuple[ObserverLease, ...] = ()
    delegations: Tuple[ObserverDelegation, ...] = ()
    corrupt_runs: Count = 0
    corrupt_merges: Count = 0
    corrupt_delegations: Count = 0
    repo_error: Identifier | Literal[""] = ""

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


@dataclass(frozen=True)
class ObserverEvent:
    event_id: Optional[Identifier] = None
    ts: Optional[IsoTimestamp] = None
    component: Optional[Identifier] = None
    action: Optional[Identifier] = None
    exit_code: Optional[SignedInt] = None
    is_anomaly: Optional[bool] = None
    anomaly_type: Optional[Identifier] = None


@dataclass(frozen=True)
class ObserverUsage:
    provider: Literal["codex", "agy"]
    count: Count
    input_tokens: Optional[Count] = None
    cached_input_tokens: Optional[Count] = None
    output_tokens: Optional[Count] = None
    reasoning_tokens: Optional[Count] = None
    duration_ms: Optional[Count] = None


@dataclass(frozen=True)
class ObserverLedgerSnapshot:
    events: Tuple[ObserverEvent, ...] = ()
    usage: Tuple[ObserverUsage, ...] = ()
    corrupt_events: Count = 0

    def __post_init__(self) -> None:
        # Materialize dictionary inputs once so the snapshot retains only frozen public rows.
        for name, kind in (("events", ObserverEvent), ("usage", ObserverUsage)):
            rows = getattr(self, name)
            if type(rows) is not tuple:
                raise TypeError(f"Expected a tuple of {kind.__name__}")
            records = tuple(kind(**row) if type(row) is dict else row for row in rows)
            for record in records:
                if type(record) is not kind or any(
                    type(value) not in (str, bool, int, type(None)) for value in vars(record).values()
                ):
                    raise TypeError(f"Invalid observer row for {kind.__name__}")
            object.__setattr__(self, name, records)
        if type(self.corrupt_events) is not int or self.corrupt_events < 0:
            raise ValueError("Invalid observer event count")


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
