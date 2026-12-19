"""Append and summarize local facts through the ledger port."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import fields
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import subprocess
from typing import get_args, get_type_hints
from uuid import uuid4

from contracts.ports.ledger_contract import (
    FactEventInput,
    LedgerStatsSummary,
    VALID_ACTIONS,
    VALID_COMPONENTS,
    VALID_PROVIDERS,
)
from contracts.ports.observer_contract import ObserverEvent, ObserverLedgerSnapshot, ObserverUsage
from contracts.primitives.runtime_env import clean_git_env
from vocab import BbxError, EventId

from ._index import find_key, refresh_keys
from .projection import anomaly_code, enum_value, to_outbound_allowlist_record
from .storage import append_record, daily_files, events_directory, open_regular, read_records, sync_record_file


def _digest(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def _repo_hash(repo: str) -> str:
    if not repo:
        return "unknown"
    target = os.path.realpath(repo) if os.path.exists(repo) else repo
    return "repo_" + _digest(target)[:12]


_EVENT_HINTS = get_type_hints(ObserverEvent)
_EVENT_FIELDS = {
    field.name: tuple(kind for kind in get_args(_EVENT_HINTS[field.name]) if kind is not type(None))
    for field in fields(ObserverEvent)
}
_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")


def _observer_hashes(repo: str) -> set[str]:
    if not repo:
        return set()
    workspace = Path(repo).expanduser().resolve()
    hashes = {_repo_hash(str(workspace))}
    metadata = workspace / ".git"
    if metadata.is_file() and not metadata.is_symlink():
        env = clean_git_env()
        env["GIT_OPTIONAL_LOCKS"] = "0"
        result = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, timeout=3, env=env,
        )
        common = Path(os.fsdecode(result.stdout).removesuffix("\n"))
        if result.returncode == 0 and common.name == ".git":
            hashes.add(_repo_hash(str(common.parent)))
    return hashes


def _total(samples: list[dict], field: str) -> int | None:
    # A partial sum would understate usage when a response lacks this measurement.
    values = [item.get(field) for item in samples]
    return sum(values) if all(type(v) is int and v >= 0 for v in values) else None


def _usage(events: list[dict]) -> Iterator[ObserverUsage]:
    for provider, actions in (("codex", ("turn_complete", "turn_failed")), ("agy", ("agy_response",))):
        samples = [event for event in events if event.get("provider") == provider
                   and event.get("action") in actions]
        if not samples:
            continue
        row = {"provider": provider, "count": len(samples)}
        metrics = [event["metrics"] if isinstance(event.get("metrics"), dict) else {} for event in samples]
        for field in _TOKEN_FIELDS:
            row[field] = _total(metrics, field)
        if provider == "agy":
            row["duration_ms"] = _total(metrics, "response_duration_ms")
        else:
            row["duration_ms"] = _total(samples, "duration_ms")
        yield ObserverUsage(**row)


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


class FactLedger:
    """Store UTC daily events under a dedicated local log directory."""

    def __init__(self, log_dir: str | os.PathLike[str]) -> None:
        self._log_dir = Path(log_dir)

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
        action = enum_value(event.action, VALID_ACTIONS, "other_tool")
        delegation = action.startswith("delegate_")
        if delegation and key is not None:
            key = "delegate:" + _digest(key)
        with events_directory(self._log_dir, write=True) as dir_fd:
            if key is not None:
                if existing := find_key(dir_fd, key):
                    return existing
            elif not delegation and event.preflight_event_id:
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
                    "workspace": event.workspace,
                    "repo": event.repo,
                    "conversation_id": event.conversation_id,
                    "transcript_path": event.transcript_path,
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
            append_record(dir_fd, name, record)
            if key is not None:
                refresh_keys(dir_fd, name)
            return event_id

    def has_preflight_event(self, preflight_event_id: str) -> bool:
        if not preflight_event_id:
            return False
        with events_directory(self._log_dir) as dir_fd:
            return dir_fd is not None and _find_preflight(dir_fd, preflight_event_id) is not None

    def observer_snapshot(self, repo: str = "", *, limit: int = 20) -> ObserverLedgerSnapshot:
        """Read newest matching events and count malformed complete rows in scanned journals."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        hashes = _observer_hashes(repo)
        recent = []
        corrupt = 0

        def count_corrupt(count: int) -> None:
            nonlocal corrupt
            corrupt += count

        with events_directory(self._log_dir) as dir_fd:
            if dir_fd is None:
                return ObserverLedgerSnapshot()
            for name in reversed(list(daily_files(dir_fd))):
                matches = deque(maxlen=limit - len(recent))
                with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    for record in read_records(stream, on_corrupt=count_corrupt):
                        if not isinstance(record.get("repo_hash"), str):
                            corrupt += 1
                            continue
                        if not hashes or record["repo_hash"] in hashes:
                            matches.append(record)
                recent.extend(reversed(matches))
                if len(recent) == limit:
                    break
        events = tuple(
            ObserverEvent(**{
                key: row[key] for key, kinds in _EVENT_FIELDS.items() if type(row.get(key)) in kinds
            })
            for row in recent
        )
        return ObserverLedgerSnapshot(events, tuple(_usage(recent)), corrupt)

    def summarize_recent(self, *, workspace: str = "", limit: int = 50) -> LedgerStatsSummary:
        """Summarize retained matching events and return up to limit recent anomalies."""
        total = anomaly_count = 0
        recent = deque(maxlen=max(0, limit))
        metric_totals = {"tok_per_sec": 0.0, "cache_hit_rate": 0.0}
        metric_counts = dict.fromkeys(metric_totals, 0)
        workspace_hash = _digest(workspace)
        with events_directory(self._log_dir) as dir_fd:
            if dir_fd is None:
                return LedgerStatsSummary(0, 0)
            for _, record in _records(dir_fd):
                local = record.get("local_only")
                if workspace and (not isinstance(local, dict) or (
                    local.get("workspace") != workspace and local.get("workspace_hash") != workspace_hash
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
