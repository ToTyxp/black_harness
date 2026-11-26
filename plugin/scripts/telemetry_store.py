#!/usr/bin/env python3
"""Local-only trusted telemetry store for codex-blackbox plugin.

Security invariants:
1. Raw diagnostics and local file paths are persisted ONLY to local 0600 JSONL files
   inside CODEX_BLACKBOX_LOG_DIR (default ~/.gemini-codex-runs/logs).
2. Outbound serializer `to_outbound_allowlist_record()` strips ALL raw text, stderr,
   prompts, and local paths—emitting strictly enumerated/numeric/hashed metadata.
"""

from collections import deque
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from typing import Optional

RUNTIME_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

from bbx_hook_events import (  # noqa: E402
    PROBE_COUNTERS, PROBE_ENUMS, PROBE_NUMBERS, VALID_ACTIONS, VALID_ANOMALY_TYPES, VALID_COMPONENTS,
    canonical_alert_code, compact_line, default_severity, project_merge_telemetry, project_probe_metrics,
    to_outbound_allowlist_record,
)
from guards.policy import BBX_LOG_ROOT  # noqa: E402


def get_log_dir() -> str:
    override = os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip()
    return os.path.abspath(os.path.expanduser(override or BBX_LOG_ROOT))


def ensure_private_dir(path: str) -> None:
    with _open_directory(path, create=True):
        pass


@contextmanager
def _open_directory(path, *, dir_fd=None, create=False):
    if create:
        if dir_fd is None:
            os.makedirs(path, mode=0o700, exist_ok=True)
        else:
            try:
                os.mkdir(path, mode=0o700, dir_fd=dir_fd)
            except FileExistsError:
                pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if create:
            _set_mode(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_regular(name, flags=os.O_RDONLY, *, dir_fd=None):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Expected a regular file", name)
        yield fd
    finally:
        os.close(fd)


def _set_mode(fd, mode):
    try:
        os.fchmod(fd, mode)
    except OSError:
        pass


@contextmanager
def _exclusive_lock(dir_fd, name):
    with open_regular(name, os.O_CREAT | os.O_RDWR, dir_fd=dir_fd) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def _truncate_incomplete_line(fd):
    size = end = os.fstat(fd).st_size
    while end:
        start = max(0, end - 64 * 1024)
        newline = os.pread(fd, end - start, start).rfind(b"\n")
        if newline >= 0:
            end = start + newline + 1
            break
        end = start
    if end != size:
        os.ftruncate(fd, end)


def append_jsonl_records(name, records, *, dir_fd=None):
    """Append complete JSONL records under the caller's exclusive lock."""
    if not records:
        return
    payload = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records).encode("utf-8")
    with open_regular(name, os.O_CREAT | os.O_RDWR | os.O_APPEND, dir_fd=dir_fd) as fd:
        _set_mode(fd, 0o600)
        _truncate_incomplete_line(fd)
        remaining = memoryview(payload)
        while remaining:
            written = os.write(fd, remaining)
            if not written:
                raise OSError("JSONL write made no progress")
            remaining = remaining[written:]
        os.fsync(fd)


def hash_repo(workspace: str) -> str:
    if not workspace:
        return "unknown"
    norm = os.path.realpath(os.path.expanduser(workspace))
    return "repo_" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def append_event(
    *,
    component: str,
    action: str,
    exit_code: int,
    is_anomaly: bool,
    anomaly_type: str = "NONE",
    workspace: str = "",
    conversation_id: str = "",
    transcript_path: str = "",
    codex_rollout: str = "",
    raw_diag: str = "",
    duration_ms: int = 0,
    metrics: Optional[dict] = None,
    git_stat: Optional[str] = None,
    goal: Optional[str] = None,
    intent: Optional[str] = None,
    merge_telemetry: Optional[dict] = None,
) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    day_str = now.strftime("%Y-%m-%d")
    ts_iso = now.isoformat()
    ts_minute = now.strftime("%Y-%m-%dT%H:%MZ")
    event_id = f"evt_{now.strftime('%Y%m%d')}_{uuid.uuid4().hex[:12]}"

    comp = component if component in VALID_COMPONENTS else "other"
    anom = anomaly_type if anomaly_type in VALID_ANOMALY_TYPES else "TOOL_EXEC_ERROR"
    if not is_anomaly:
        anom = "NONE"

    safe_act = action if action in VALID_ACTIONS else "other_tool"

    record = {
        "event_id": event_id,
        "ts": ts_iso,
        "ts_minute": ts_minute,
        "repo_hash": hash_repo(workspace),
        "component": comp,
        "action": safe_act,
        "exit_code": int(exit_code),
        "duration_ms": max(0, int(duration_ms)),
        "is_anomaly": bool(is_anomaly),
        "anomaly_type": anom,
        # Strictly local-only fields (NEVER included in outbound allowlist):
        "local_only": {
            "workspace": os.path.realpath(workspace) if workspace else "",
            "conversation_id": conversation_id or "",
            "transcript_path": os.path.realpath(transcript_path) if transcript_path else "",
            "codex_rollout": os.path.realpath(codex_rollout) if codex_rollout else "",
            "raw_diag": (raw_diag or "")[:4096],
            **{key: compact_line(value) for key, value in (
                ("git_stat", git_stat), ("goal", goal), ("intent", intent),
            ) if value is not None},
        },
    }

    if metrics is not None:
        record["metrics"] = project_probe_metrics(metrics)
    if merge_telemetry is not None:
        record["merge_telemetry"] = project_merge_telemetry(merge_telemetry)

    with _open_directory(get_log_dir(), create=True) as log_fd, _exclusive_lock(log_fd, ".events.lock"):
        with _open_directory("events", dir_fd=log_fd, create=True) as events_fd:
            append_jsonl_records(f"{day_str}.jsonl", [record], dir_fd=events_fd)

    return event_id


def alert_fingerprint(event: dict) -> str:
    record = to_outbound_allowlist_record(event)
    fields = ("repo_hash", "component", "action", "anomaly_type")
    key = "|".join(record[field] for field in fields)
    return "fp_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _can_prune_event_file(dir_fd: int, name: str, offset: int, protected_event_ids: set[str]) -> bool:
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode) or offset != entry.st_size:
        return False
    with open_regular(name, dir_fd=dir_fd) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
        initial = os.fstat(fd)
        if not os.path.samestat(entry, initial) or offset != initial.st_size:
            return False
        for line in stream:
            if not line.endswith(b"\n"):
                return False
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            event_id = event.get("event_id") if isinstance(event, dict) else None
            if event_id is not None and str(event_id) in protected_event_ids:
                return False
        current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return (
            stat.S_ISREG(current.st_mode)
            and os.path.samestat(initial, current)
            and (current.st_size, current.st_mtime_ns) == (initial.st_size, initial.st_mtime_ns)
        )


def prune_expired_events(
    log_dir: str,
    *,
    retention_days: int,
    protected_event_ids: set[str],
    cursor_files: dict[str, int],
    today: Optional[dt.date] = None,
) -> tuple[list[str], dict[str, int]]:
    deleted = []
    new_cursor = dict(cursor_files)
    if retention_days <= 0:
        return deleted, new_cursor

    today = today or dt.datetime.now(dt.timezone.utc).date()
    cutoff = today - dt.timedelta(days=retention_days)
    try:
        with (_open_directory(log_dir) as log_fd,
              _exclusive_lock(log_fd, ".events.lock"),
              _open_directory("events", dir_fd=log_fd) as dir_fd):
            for name in sorted(os.listdir(dir_fd)):
                match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.jsonl", name, flags=re.ASCII)
                if not match:
                    continue
                try:
                    file_date = dt.date.fromisoformat(match[1])
                    if file_date >= cutoff or file_date == today:
                        continue
                    offset = int(cursor_files.get(name) or 0)
                    if _can_prune_event_file(dir_fd, name, offset, protected_event_ids):
                        os.unlink(name, dir_fd=dir_fd)
                        deleted.append(name)
                        new_cursor.pop(name, None)
                except (OSError, ValueError, TypeError):
                    continue
    except OSError:
        pass
    return deleted, new_cursor


def iter_event_files(events_dir, *, newest_first=False):
    """Yield each regular event file opened relative to its pinned directory."""
    parent, directory = os.path.split(os.path.normpath(events_dir))
    try:
        with (_open_directory(parent or ".") as log_fd,
              _open_directory(directory, dir_fd=log_fd) as events_fd):
            for name in sorted(os.listdir(events_fd), reverse=newest_first):
                if not name.endswith(".jsonl"):
                    continue
                try:
                    with open_regular(name, dir_fd=events_fd) as fd:
                        with os.fdopen(fd, "rb", closefd=False) as stream:
                            yield name, stream
                except OSError:
                    continue
    except OSError:
        return


def _event_files(log_dir=None, *, newest_first=False):
    return iter_event_files(os.path.join(log_dir or get_log_dir(), "events"), newest_first=newest_first)


def _read_events(stream):
    try:
        for line in stream:
            if not line.endswith(b"\n"):
                continue
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict):
                yield event
    except OSError:
        return


def latest_probe_metrics(workspace: str = "") -> dict:
    """Prefer the latest measured turn in this workspace, with a global fallback."""
    repo_hash = hash_repo(workspace)
    fallback = {}
    for _, stream in _event_files(newest_first=True):
        latest = matching = {}
        for event in _read_events(stream):
            if metrics := project_probe_metrics(event.get("metrics")):
                latest = metrics
                if event.get("repo_hash") == repo_hash:
                    matching = metrics
        if matching or (not workspace and latest):
            return matching or latest
        fallback = fallback or latest
    return fallback


def summarize_probe_stats(limit: int = 20) -> dict:
    """Summarize the latest measured runs with privacy-safe samples."""
    limit = max(0, limit)
    records = []
    if limit:
        for _, stream in _event_files(newest_first=True):
            recent = deque(
                (to_outbound_allowlist_record(event) for event in _read_events(stream) if event.get("metrics")),
                maxlen=limit - len(records),
            )
            records.extend(reversed(recent))
            if len(records) == limit:
                break
    metrics = [record["metrics"] for record in records]
    spawn = [run["spawn_ms"] for run in metrics if "spawn_ms" in run]
    return {
        "sample_count": len(metrics),
        "pool_hits": sum(run.get("pool_hit", False) for run in metrics),
        "mean_spawn_ms": round(sum(spawn) / len(spawn), 3) if spawn else None,
        **{counter: sum(run.get(counter, 0) for run in metrics) for counter in sorted(PROBE_COUNTERS)},
        "samples": records,
    }


def lookup_local_events(event_ids: set[str], log_dir: Optional[str] = None) -> dict[str, dict]:
    """Trusted local lookup used exclusively by Role B inside local session."""
    if not event_ids:
        return {}
    found: dict[str, dict] = {}
    for _, stream in _event_files(log_dir):
        for event in _read_events(stream):
            eid = event.get("event_id")
            if isinstance(eid, str) and eid in event_ids:
                found[eid] = event
    return found
