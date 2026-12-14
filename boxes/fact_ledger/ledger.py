"""Append and summarize local facts through the ledger port."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from contracts.ledger_contract import (
    FactEventInput,
    LedgerStatsSummary,
    VALID_ACTIONS,
    VALID_COMPONENTS,
)
from vocab import BbxError, EventId

from .projection import anomaly_code, enum_value, to_outbound_allowlist_record
from .storage import append_record, daily_files, events_directory, open_regular, read_records, sync_record_file


def _repo_hash(repo: str) -> str:
    if not repo:
        return "unknown"
    target = os.path.realpath(repo) if os.path.exists(repo) else repo
    digest = hashlib.sha256(os.fsencode(target)).hexdigest()
    return "repo_" + digest[:12]


def _records(dir_fd: int) -> Iterator[tuple[str, dict]]:
    for name in daily_files(dir_fd):
        with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            for record in read_records(stream):
                yield name, record


def _find_preflight(dir_fd: int, preflight_id: str) -> tuple[str, EventId] | None:
    for name, record in _records(dir_fd):
        event_id = record.get("event_id")
        if isinstance(event_id, str) and event_id and (
            event_id == preflight_id or record.get("preflight_event_id") == preflight_id
        ):
            return name, EventId(event_id)
    return None


@dataclass
class _DailyKeys:
    """Index complete records only. Writers refresh the append-only suffix under flock."""

    identity: tuple[int, int]
    offset: int = 0
    ids: dict[str, EventId] = field(default_factory=dict)


class FactLedger:
    """Store UTC daily events under a dedicated local log directory."""

    def __init__(self, log_dir: str | os.PathLike[str]) -> None:
        self._log_dir = Path(log_dir)
        self._keys: dict[str, _DailyKeys] = {}

    def _find_key(self, dir_fd: int, key: str) -> EventId | None:
        for name in daily_files(dir_fd):
            with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                info = os.fstat(fd)
                identity = (info.st_dev, info.st_ino)
                index = self._keys.get(name)
                if index is None or index.identity != identity or info.st_size < index.offset:
                    index = self._keys[name] = _DailyKeys(identity)
                stream.seek(index.offset)
                for record in read_records(stream):
                    stored = record.get("idempotency_key")
                    if isinstance(stored, str):
                        event_id = record.get("event_id")
                        if not isinstance(event_id, str) or not event_id:
                            raise ValueError("Missing event ID for ledger key")
                        index.ids.setdefault(stored, EventId(event_id))
                    index.offset = stream.tell()
            if key in index.ids:
                sync_record_file(dir_fd, name)
                return index.ids[key]
        return None

    def append_event(self, event: FactEventInput) -> EventId:
        """A keyed phase is acknowledged only after durable persistence."""
        try:
            return self._append(event)
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            if event.idempotency_key is not None or event.action == "turn_preflight":
                raise BbxError("ledger", "LEDGER_WRITE_FAILED") from exc
            raise

    def _append(self, event: FactEventInput) -> EventId:
        key = event.idempotency_key
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError("Expected a non-empty idempotency key")
        with events_directory(self._log_dir, write=True) as dir_fd:
            if key is not None:
                if existing := self._find_key(dir_fd, key):
                    return existing
            elif event.preflight_event_id:
                if match := _find_preflight(dir_fd, event.preflight_event_id):
                    name, existing = match
                    if event.action == "turn_preflight":
                        sync_record_file(dir_fd, name)
                    return existing

            now = datetime.now(timezone.utc)
            event_id = EventId(f"evt_{now:%Y%m%d}_{uuid4().hex[:12]}")
            record = {
                "event_id": event_id,
                "ts": now.isoformat(),
                "ts_minute": now.strftime("%Y-%m-%dT%H:%MZ"),
                "repo_hash": _repo_hash(event.repo or event.workspace),
                "component": enum_value(event.component, VALID_COMPONENTS, "other"),
                "action": enum_value(event.action, VALID_ACTIONS, "other_tool"),
                "exit_code": event.exit_code,
                "duration_ms": max(0, event.duration_ms),
                "is_anomaly": event.is_anomaly,
                "anomaly_type": anomaly_code(event.anomaly_type, event.is_anomaly),
                "local_only": {
                    "workspace": event.workspace,
                    "repo": event.repo,
                    "conversation_id": event.conversation_id,
                    "transcript_path": event.transcript_path,
                    "raw_diag": event.raw_diag,
                },
            }
            if event.preflight_event_id:
                record["preflight_event_id"] = event.preflight_event_id
            if key is not None:
                record["idempotency_key"] = key
            if event.correlation_id is not None:
                record["correlation_id"] = event.correlation_id
            if event.metrics is not None:
                record["metrics"] = dict(event.metrics)
            if event.merge_telemetry is not None:
                record["merge_telemetry"] = dict(event.merge_telemetry)
            append_record(dir_fd, f"{now.date().isoformat()}.jsonl", record)
            return event_id

    def has_preflight_event(self, preflight_event_id: str) -> bool:
        if not preflight_event_id:
            return False
        with events_directory(self._log_dir) as dir_fd:
            return dir_fd is not None and _find_preflight(dir_fd, preflight_event_id) is not None

    def summarize_recent(self, *, workspace: str = "", limit: int = 50) -> LedgerStatsSummary:
        """Summarize retained matching events and return up to limit recent anomalies."""
        total = anomaly_count = 0
        recent = deque(maxlen=max(0, limit))
        metric_totals = {"tok_per_sec": 0.0, "cache_hit_rate": 0.0}
        metric_counts = dict.fromkeys(metric_totals, 0)
        with events_directory(self._log_dir) as dir_fd:
            if dir_fd is None:
                return LedgerStatsSummary(0, 0)
            for _, record in _records(dir_fd):
                local = record.get("local_only")
                if workspace and (not isinstance(local, dict) or local.get("workspace") != workspace):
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
