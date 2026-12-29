"""Append and summarize local facts through the ledger port."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from contracts.ports.ledger_contract import (
    FactEventInput,
    LedgerStatsSummary,
    VALID_ACTIONS,
    VALID_COMPONENTS,
    VALID_PROVIDERS,
)
from contracts.primitives.runtime_env import resolve_canonical_path
from vocab import BbxError, EventId

from ._index import WriteIndex, _reference_key, has_reference
from .projection import anomaly_code, enum_value, to_outbound_allowlist_record
from .storage import append_record, append_records, daily_files, events_directory, open_regular, read_records


def _digest(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def _local_path(value: str | None) -> str | dict[str, str] | None:
    """Tag filesystem bytes separately so no literal UTF-8 path can alias them."""
    if value is None:
        return None
    try:
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        return {"fs_bytes_hex": os.fsencode(value).hex()}
    return value


def _repo_hash(repo: str) -> str:
    if not repo:
        return "unknown"
    target = str(resolve_canonical_path(repo))
    return "repo_" + _digest(target)[:12]


def _records(dir_fd: int) -> Iterator[dict]:
    for name in daily_files(dir_fd):
        with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            yield from read_records(stream)


def _record(event: FactEventInput, action: str, key: str | None) -> tuple[str, dict]:
    delegation = action.startswith("delegate_")
    now = datetime.now(timezone.utc)
    event_id = EventId(f"evt_{now:%Y%m%d}_{uuid4().hex[:12]}")
    record = {
        "event_id": event_id,
        "ts": now.isoformat(),
        "ts_minute": now.strftime("%Y-%m-%dT%H:%MZ"),
        "repo_hash": _repo_hash(event.repo or event.workspace),
        "component": enum_value(event.component, VALID_COMPONENTS, "other"),
        "action": action,
        "exit_code": event.exit_code,
        "duration_ms": max(0, event.duration_ms),
        "is_anomaly": event.is_anomaly,
        "anomaly_type": anomaly_code(event.anomaly_type, event.is_anomaly),
    }
    if provider := enum_value(event.provider, VALID_PROVIDERS, ""):
        record["provider"] = provider
    if event.metrics is not None:
        record["metrics"] = dict(event.metrics)
    if delegation:
        # Delegation scopes and lock headers stay out of the local journal too.
        record = {
            **to_outbound_allowlist_record(record),
            "ts": record["ts"],
            "is_anomaly": record["anomaly_type"] != "NONE",
            "local_only": {"workspace_hash": _digest(event.workspace)},
        }
    else:
        record["local_only"] = {
            "workspace": _local_path(event.workspace),
            "repo": _local_path(event.repo),
            "conversation_id": event.conversation_id,
            "transcript_path": _local_path(event.transcript_path),
            "raw_diag": event.raw_diag,
        }
        if event.preflight_event_id:
            record["preflight_event_id"] = event.preflight_event_id
        if event.correlation_id is not None:
            record["correlation_id"] = event.correlation_id
        if event.merge_telemetry is not None:
            record["merge_telemetry"] = dict(event.merge_telemetry)
    if key is not None:
        record["idempotency_key"] = key
    name = f"{now.date().isoformat()}.jsonl"
    return name, record


class FactLedger:
    """Store UTC daily events under a dedicated local log directory."""

    def __init__(self, log_dir: str | os.PathLike[str]) -> None:
        self._log_dir = Path(log_dir)

    def append_event(self, event: FactEventInput) -> EventId:
        """A keyed phase is acknowledged only after durable persistence."""
        return self._append((event,), single=True)[0]

    def append_events(self, events: Sequence[FactEventInput]) -> tuple[EventId, ...]:
        if not events:
            return ()
        return self._append(events, single=False)

    def _append(self, events: Sequence[FactEventInput], *, single: bool) -> tuple[EventId, ...]:
        ids = []
        records: dict[str, list[dict]] = {}
        try:
            with events_directory(self._log_dir, write=True) as dir_fd:
                index = WriteIndex(dir_fd, single=single)
                for event in events:
                    key = event.idempotency_key
                    if key is not None and (not isinstance(key, str) or not key.strip()):
                        raise ValueError("Expected a non-empty idempotency key")
                    action = enum_value(event.action, VALID_ACTIONS, "other_tool")
                    delegation = action.startswith("delegate_")
                    if delegation and key is not None:
                        key = "delegate:" + _digest(key)
                    ref = None if delegation else event.preflight_event_id
                    existing = None
                    if key is not None:
                        key = _reference_key(key)
                        existing = index.find_key(key)
                    elif ref:
                        existing = index.find_reference(_reference_key(ref), reservation=action == "turn_preflight")
                    if existing:
                        ids.append(existing)
                        continue
                    name, record = _record(event, action, key)
                    records.setdefault(name, []).append(record)
                    ids.append(record["event_id"])
                    index.stage(name, record)
                for name, batch in records.items():
                    if single:
                        append_record(dir_fd, name, batch[0])
                    else:
                        append_records(dir_fd, name, batch)
                index.publish()
            return tuple(ids)
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            if any(e.idempotency_key is not None or e.action == "turn_preflight" for e in events):
                raise BbxError("ledger", "LEDGER_WRITE_FAILED") from exc
            raise

    def has_preflight_event(self, preflight_event_id: str) -> bool:
        if not preflight_event_id:
            return False
        with events_directory(self._log_dir) as dir_fd:
            return dir_fd is not None and has_reference(dir_fd, preflight_event_id)

    def summarize_recent(self, *, workspace: str = "", limit: int = 50) -> LedgerStatsSummary:
        """Summarize retained matching events and return up to limit recent anomalies."""
        total = anomaly_count = 0
        recent = deque(maxlen=max(0, limit))
        metric_totals = {"tok_per_sec": 0.0, "cache_hit_rate": 0.0}
        metric_counts = dict.fromkeys(metric_totals, 0)
        workspace_hash = _digest(workspace)
        workspace_path = _local_path(workspace)
        with events_directory(self._log_dir) as dir_fd:
            if dir_fd is None:
                return LedgerStatsSummary(0, 0)
            for record in _records(dir_fd):
                local = record.get("local_only")
                if workspace and (not isinstance(local, dict) or (
                    local.get("workspace") != workspace_path and local.get("workspace_hash") != workspace_hash
                )):
                    continue
                total += 1
                projected = to_outbound_allowlist_record(record)
                if projected["anomaly_type"] != "NONE":
                    anomaly_count += 1
                    recent.append(projected)
                for key, value in projected.get("metrics", {}).items():
                    if key in metric_totals:
                        metric_totals[key] += value
                        metric_counts[key] += 1
        averages = [metric_totals[key] / count if count else None for key, count in metric_counts.items()]
        return LedgerStatsSummary(total, anomaly_count, tuple(reversed(recent)), *averages)
