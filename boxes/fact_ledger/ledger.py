"""Append, query and retain local facts through the ledger port."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from contracts.ledger_contract import (
    FactEventInput,
    LedgerStatsSummary,
    LocalAnomalyRecord,
    SessionPointerRecord,
    VALID_ACTIONS,
    VALID_COMPONENTS,
)
from vocab import EventId

from .projection import anomaly_code, enum_value, to_outbound_allowlist_record
from .storage import (
    append_record, daily_files, event_file_date, locked_events, open_regular, read_records, seek_record_boundary,
)


def _repo_hash(repo: str) -> str:
    if not repo:
        return "unknown"
    target = os.path.realpath(repo) if os.path.exists(repo) else repo
    digest = hashlib.sha256(target.encode("utf-8", "surrogatepass")).hexdigest()
    return "repo_" + digest[:12]


def _offsets(cursor: str) -> dict[str, int]:
    if not cursor:
        return {}
    try:
        offsets = json.loads(cursor)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid ledger cursor") from exc
    if not isinstance(offsets, dict) or any(
        event_file_date(name) is None or type(offset) is not int or offset < 0
        for name, offset in offsets.items()
    ):
        raise ValueError("Invalid ledger cursor")
    return offsets


def _records(dir_fd: int) -> Iterator[dict]:
    for name, _ in daily_files(dir_fd):
        with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            for _, record in read_records(stream):
                if record is not None:
                    yield record


def _find_preflight(dir_fd: int, preflight_id: str) -> EventId | None:
    for record in _records(dir_fd):
        event_id = record.get("event_id")
        if isinstance(event_id, str) and event_id and (
            event_id == preflight_id or record.get("preflight_event_id") == preflight_id
        ):
            return EventId(event_id)
    return None


class FactLedger:
    """Store UTC daily events under a dedicated local log directory."""

    def __init__(self, log_dir: str | os.PathLike[str]) -> None:
        self._log_dir = Path(log_dir)

    def append_event(self, event: FactEventInput) -> EventId:
        """Return the existing event ID when the preflight reference is already recorded."""
        with locked_events(self._log_dir, write=True, create=True) as dir_fd:
            if event.preflight_event_id:
                if existing := _find_preflight(dir_fd, event.preflight_event_id):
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
            if event.metrics is not None:
                record["metrics"] = dict(event.metrics)
            if event.merge_telemetry is not None:
                record["merge_telemetry"] = dict(event.merge_telemetry)
            append_record(dir_fd, f"{now.date().isoformat()}.jsonl", record)
            return event_id

    def has_preflight_event(self, preflight_event_id: str) -> bool:
        if not preflight_event_id:
            return False
        with locked_events(self._log_dir) as dir_fd:
            return dir_fd is not None and _find_preflight(dir_fd, preflight_event_id) is not None

    def summarize_recent(self, *, workspace: str = "", limit: int = 50) -> LedgerStatsSummary:
        """Summarize retained matching events and return up to limit recent anomalies."""
        total = anomaly_count = 0
        recent = deque(maxlen=max(0, limit))
        metric_totals = {"tok_per_sec": 0.0, "cache_hit_rate": 0.0}
        metric_counts = dict.fromkeys(metric_totals, 0)
        with locked_events(self._log_dir) as dir_fd:
            if dir_fd is None:
                return LedgerStatsSummary(0, 0)
            for record in _records(dir_fd):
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

    def current_tail_cursor(self) -> str:
        """Return an opaque cursor pinned to the end of the last complete record per daily file."""
        with locked_events(self._log_dir) as dir_fd:
            if dir_fd is None:
                return ""
            offsets: dict[str, int] = {}
            for name, _ in daily_files(dir_fd):
                with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    last_offset = 0
                    for offset, _record in read_records(stream):
                        last_offset = offset
                    if last_offset > 0:
                        offsets[name] = last_offset
        return json.dumps(offsets, sort_keys=True, separators=(",", ":")) if offsets else ""

    def read_outbound_allowlist_batch(
        self, *, since_cursor: str = "", limit: int = 200,
    ) -> tuple[tuple[Mapping[str, Any], ...], str]:
        """Advance an opaque per-day cursor through complete records only."""
        if limit <= 0:
            return (), since_cursor
        offsets = _offsets(since_cursor)
        records = []
        with locked_events(self._log_dir) as dir_fd:
            if dir_fd is None:
                return (), ""
            files = list(daily_files(dir_fd))
            next_offsets = {name: offsets[name] for name, _ in files if name in offsets}
            for name, _ in files:
                with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    start = seek_record_boundary(stream, offsets.get(name, 0))
                    if start == 0:
                        next_offsets.pop(name, None)
                    for offset, record in read_records(stream):
                        next_offsets[name] = offset
                        if record is not None:
                            records.append(to_outbound_allowlist_record(record))
                            if len(records) == limit:
                                break
                if len(records) == limit:
                    break
        cursor = json.dumps(next_offsets, sort_keys=True, separators=(",", ":")) if next_offsets else ""
        return tuple(records), cursor

    def read_local_session_pointers(
        self,
        *,
        repo_hash: str = "",
        since_cursor: str = "",
        limit: int = 200,
    ) -> tuple[tuple[SessionPointerRecord, ...], str]:
        """Advance an opaque per-day cursor over local stop_check and merge_main session pointers."""
        if limit <= 0:
            return (), since_cursor
        offsets = _offsets(since_cursor)
        records: list[SessionPointerRecord] = []
        with locked_events(self._log_dir) as dir_fd:
            if dir_fd is None:
                return (), ""
            files = list(daily_files(dir_fd))
            next_offsets = {name: offsets[name] for name, _ in files if name in offsets}
            for name, _ in files:
                with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    start = seek_record_boundary(stream, offsets.get(name, 0))
                    if start == 0:
                        next_offsets.pop(name, None)
                    for offset, record in read_records(stream):
                        next_offsets[name] = offset
                        if record is None:
                            continue
                        action = record.get("action")
                        if action not in {"stop_check", "merge_main"}:
                            continue
                        rec_hash = str(record.get("repo_hash") or "unknown")
                        if repo_hash and rec_hash != repo_hash:
                            continue
                        local = record.get("local_only")
                        if not isinstance(local, dict):
                            continue
                        conv_id = local.get("conversation_id")
                        if type(conv_id) is not str or not conv_id.strip():
                            continue
                        t_path = local.get("transcript_path")
                        raw_diag = local.get("raw_diag")
                        ws = local.get("workspace")
                        rp = local.get("repo")
                        records.append(
                            SessionPointerRecord(
                                event_id=str(record.get("event_id") or ""),
                                ts=str(record.get("ts") or ""),
                                repo_hash=rec_hash,
                                action=str(action),
                                workspace=ws if type(ws) is str else "",
                                repo=rp if type(rp) is str else "",
                                conversation_id=conv_id.strip(),
                                transcript_path=t_path if type(t_path) is str else "",
                                artifact_dir=raw_diag if type(raw_diag) is str else "",
                            )
                        )
                        if len(records) == limit:
                            break
                if len(records) == limit:
                    break
        cursor = json.dumps(next_offsets, sort_keys=True, separators=(",", ":")) if next_offsets else ""
        return tuple(records), cursor

    def read_local_anomaly_events(
        self,
        *,
        repo_hash: str = "",
        since_cursor: str = "",
        limit: int = 200,
    ) -> tuple[tuple[LocalAnomalyRecord, ...], str]:
        """Advance an opaque per-day cursor over local anomaly records retaining local_only.raw_diag."""
        if limit <= 0:
            return (), since_cursor
        offsets = _offsets(since_cursor)
        records: list[LocalAnomalyRecord] = []
        with locked_events(self._log_dir) as dir_fd:
            if dir_fd is None:
                return (), ""
            files = list(daily_files(dir_fd))
            next_offsets = {name: offsets[name] for name, _ in files if name in offsets}
            for name, _ in files:
                with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    start = seek_record_boundary(stream, offsets.get(name, 0))
                    if start == 0:
                        next_offsets.pop(name, None)
                    for offset, record in read_records(stream):
                        next_offsets[name] = offset
                        if record is None:
                            continue
                        anom = anomaly_code(record.get("anomaly_type"), record.get("is_anomaly"))
                        if anom == "NONE":
                            continue
                        rec_hash = str(record.get("repo_hash") or "unknown")
                        if repo_hash and rec_hash != repo_hash:
                            continue
                        local = record.get("local_only")
                        raw_diag = local.get("raw_diag") if isinstance(local, dict) else ""
                        exit_code = record.get("exit_code")
                        records.append(
                            LocalAnomalyRecord(
                                event_id=str(record.get("event_id") or ""),
                                ts=str(record.get("ts") or ""),
                                ts_minute=str(record.get("ts_minute") or ""),
                                repo_hash=rec_hash,
                                component=enum_value(record.get("component"), VALID_COMPONENTS, "other"),
                                action=enum_value(record.get("action"), VALID_ACTIONS, "other_tool"),
                                exit_code=exit_code if type(exit_code) is int else 1,
                                anomaly_type=anom,
                                raw_diag=raw_diag if type(raw_diag) is str else "",
                            )
                        )
                        if len(records) == limit:
                            break
                if len(records) == limit:
                    break
        cursor = json.dumps(next_offsets, sort_keys=True, separators=(",", ":")) if next_offsets else ""
        return tuple(records), cursor

    def prune_expired(self, *, retention_days: int = 30) -> int:
        if retention_days <= 0:
            return 0
        cutoff = datetime.now(timezone.utc).date() - timedelta(days=retention_days)
        removed = 0
        with locked_events(self._log_dir, write=True) as dir_fd:
            if dir_fd is None:
                return 0
            for name, day in daily_files(dir_fd):
                if day < cutoff:
                    os.unlink(name, dir_fd=dir_fd)
                    removed += 1
            if removed:
                os.fsync(dir_fd)
        return removed
