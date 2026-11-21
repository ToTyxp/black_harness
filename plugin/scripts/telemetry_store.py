#!/usr/bin/env python3
"""Local-only trusted telemetry store for codex-blackbox plugin.

Security invariants:
1. Raw diagnostics and local file paths are persisted ONLY to local 0600 JSONL files
   inside CODEX_BLACKBOX_LOG_DIR (default ~/.gemini-codex-runs/logs).
2. Outbound serializer `to_outbound_allowlist_record()` strips ALL raw text, stderr,
   prompts, and local paths—emitting strictly enumerated/numeric/hashed metadata.
"""

from collections import deque
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import uuid
from typing import Optional

VALID_COMPONENTS = {
    "plugin_hook", "codex_bridge", "worktree", "verify_module", "assemble_candidate",
    "prepare_candidate", "promote_candidate", "session_lifecycle", "other",
    "codex_net_gateway", "publish_release",
}

VALID_ANOMALY_TYPES = {
    "NONE", "SUBAGENT_GUARD_DENY", "TOOL_EXEC_ERROR", "GATE_NONZERO_EXIT", "CODEX_UPSTREAM_TIMEOUT",
    "SESSION_ERROR_STOP", "RECAST_ROUND", "ASTRA_ESCALATION",
    "SOL_COMPACTION_ESCALATION", "APPROVAL_GRAYZONE_ESCALATION",
}

VALID_ACTIONS = {
    "run_command", "read_tool", "edit_tool", "subagent_tool", "deny_locked_tool",
    "recast_notes_written", "recast_worktree", "sol_worker_run", "astra_worker_run",
    "reviewer_run", "plan_audit_run", "pool_probe", "render_receipt", "squad_lead_run", "agile_land",
    "child_create", "stage_agile", "land_batch", "child_merge", "salvage_steps",
    "stop_no_tool_call", "stop_error", "stop_user_canceled", "stop_max_invocations", "stop_other", "other_tool",
}

PROBE_COUNTERS = {
    "output_tokens", "input_tokens", "cached_input_tokens", "compaction_count",
    "subagent_spawns", "approval_green", "approval_red", "approval_gray", "suppressed_output_bytes",
}
PROBE_NUMBERS = {"spawn_ms", "tok_per_sec", "cache_hit_rate"}
PROBE_ENUMS = {
    "requested_tier": {"fast", "ultrafast", "default", "flex", "unknown"},
    "resolved_tier": {"fast", "ultrafast", "default", "flex", "unknown"},
    "effort": {"low", "medium", "high", "xhigh", "max"},
}


def project_probe_metrics(metrics: object) -> dict:
    if not isinstance(metrics, dict):
        return {}
    result = {}
    for key in PROBE_COUNTERS:
        value = metrics.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            result[key] = value
    for key in PROBE_NUMBERS:
        value = metrics.get(key)
        if type(value) in (int, float) and 0 <= value <= 2**63 - 1 and math.isfinite(value):
            result[key] = value
    for key, options in PROBE_ENUMS.items():
        value = metrics.get(key)
        if isinstance(value, str) and value in options:
            result[key] = value
    if type(metrics.get("pool_hit")) is bool:
        result["pool_hit"] = metrics["pool_hit"]
    return result


def get_log_dir() -> str:
    override = os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip()
    if override:
        return os.path.realpath(os.path.expanduser(override))
    return os.path.realpath(os.path.expanduser("~/.gemini-codex-runs/logs"))


def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def hash_repo(workspace: str) -> str:
    if not workspace:
        return "unknown"
    norm = os.path.realpath(os.path.expanduser(workspace))
    return "repo_" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def compact_line(value: str, limit: int = 500) -> str:
    """Collapse whitespace and discard non-printing controls before displaying local text."""
    printable = "".join(char for char in value if char.isprintable() or char.isspace())
    return " ".join(printable.split())[:limit].rstrip()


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
) -> str:
    log_dir = get_log_dir()
    events_dir = os.path.join(log_dir, "events")
    ensure_private_dir(log_dir)
    ensure_private_dir(events_dir)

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

    lock_path = os.path.join(log_dir, ".events.lock")
    event_file = os.path.join(events_dir, f"{day_str}.jsonl")

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        fd = os.open(event_file, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    return event_id


def to_outbound_allowlist_record(event: dict) -> dict:
    """Strict allowlist projection: zero raw text, zero paths, zero secrets can pass through."""
    def enum(key, options, default):
        value = event.get(key)
        return value if isinstance(value, str) and value in options else default

    def pattern(key, expression, default=""):
        value = event.get(key)
        return value if isinstance(value, str) and re.fullmatch(expression, value) else default

    def integer(key):
        value = event.get(key)
        return value if type(value) is int and -(2**63) <= value < 2**63 else 0

    projected = {
        "event_id": pattern("event_id", r"evt_[0-9]{8}_[a-f0-9]{12}"),
        "ts_minute": pattern("ts_minute", r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z"),
        "repo_hash": pattern("repo_hash", r"repo_[a-f0-9]{12}", "unknown"),
        "component": enum("component", VALID_COMPONENTS, "other"),
        "action": enum("action", VALID_ACTIONS, "other_tool"),
        "exit_code": integer("exit_code"),
        "anomaly_type": enum("anomaly_type", VALID_ANOMALY_TYPES, "TOOL_EXEC_ERROR"),
        "duration_ms": integer("duration_ms"),
    }
    if "metrics" in event:
        projected["metrics"] = project_probe_metrics(event["metrics"])
    return projected


def alert_fingerprint(event: dict) -> str:
    record = to_outbound_allowlist_record(event)
    fields = ("repo_hash", "component", "action", "anomaly_type")
    key = "|".join(record[field] for field in fields)
    return "fp_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def canonical_alert_code(component: str, anomaly_type: str) -> str:
    comp = component if isinstance(component, str) and component in VALID_COMPONENTS else "other"
    atype = anomaly_type if isinstance(anomaly_type, str) and anomaly_type in VALID_ANOMALY_TYPES else "TOOL_EXEC_ERROR"
    return f"{comp.upper()}__{atype.upper()}"[:48]


def default_severity(anomaly_type: str) -> str:
    return "HIGH" if anomaly_type in (
        "SESSION_ERROR_STOP", "GATE_NONZERO_EXIT", "CODEX_UPSTREAM_TIMEOUT", "SUBAGENT_GUARD_DENY",
    ) else "MEDIUM"


def _can_prune_event_file(dir_fd: int, name: str, offset: int, protected_event_ids: set[str]) -> bool:
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode) or offset < entry.st_size:
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=dir_fd), "rb") as stream:
        initial = os.fstat(stream.fileno())
        if not os.path.samestat(entry, initial) or offset < initial.st_size:
            return False
        for line in stream:
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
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
        dir_fd = os.open(os.path.join(log_dir, "events"), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return deleted, new_cursor
    try:
        lock_path = os.path.join(log_dir, ".events.lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, "rb") as lock:
            # Coordinate with append_event while checking offsets and removing files.
            fcntl.flock(lock, fcntl.LOCK_EX)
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
    finally:
        os.close(dir_fd)
    return deleted, new_cursor


def _event_files(log_dir: Optional[str] = None, *, newest_first: bool = False):
    events_dir = os.path.join(log_dir or get_log_dir(), "events")
    try:
        filenames = sorted(os.listdir(events_dir), reverse=newest_first)
    except OSError:
        return
    for filename in filenames:
        if filename.endswith(".jsonl"):
            yield os.path.join(events_dir, filename)


def _read_events(path: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.endswith("\n"):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


def latest_probe_metrics(workspace: str = "") -> dict:
    """Prefer the latest measured turn in this workspace, with a global fallback."""
    repo_hash = hash_repo(workspace)
    fallback = {}
    for path in _event_files(newest_first=True):
        latest = matching = {}
        for event in _read_events(path):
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
        for path in _event_files(newest_first=True):
            recent = deque(
                (to_outbound_allowlist_record(event) for event in _read_events(path) if event.get("metrics")),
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
    found: dict[str, dict] = {}
    for path in _event_files(log_dir):
        for event in _read_events(path):
            eid = event.get("event_id")
            if isinstance(eid, str) and eid in event_ids:
                found[eid] = event
    return found


def write_json_atomic(path: str, obj: dict) -> None:
    tmp_path = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        stream.write((json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(fd)
    os.replace(tmp_path, path)


def append_jsonl_fsync(path: str, records: list[dict]) -> None:
    if not records:
        return
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        # Discard any incomplete last record left by a crash before appending.
        size = end = stream.seek(0, os.SEEK_END)
        while end:
            start = max(0, end - 64 * 1024)
            stream.seek(start)
            newline = stream.read(end - start).rfind(b"\n")
            end = start + newline + 1
            if newline >= 0:
                break
        if end != size:
            stream.truncate(end)
        stream.write(payload)
        stream.flush()
        os.fsync(fd)


def load_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for ln in f:
            if not ln.endswith("\n"):
                continue
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    return out


def read_incremental_complete_events(events_dir: str, cursor_files: dict[str, int]) -> tuple[list[dict], dict[str, int]]:
    new_cursor = dict(cursor_files)
    events: list[dict] = []
    if not os.path.isdir(events_dir):
        return events, new_cursor

    for fn in sorted(os.listdir(events_dir)):
        if not fn.endswith(".jsonl"):
            continue
        fpath = os.path.join(events_dir, fn)
        if not os.path.isfile(fpath):
            continue
        prev_off = int(new_cursor.get(fn, 0))
        fsize = os.path.getsize(fpath)
        if fsize < prev_off:
            prev_off = 0
            new_cursor[fn] = prev_off
        if fsize == prev_off:
            continue
        with open(fpath, "rb") as f:
            f.seek(prev_off)
            chunk = f.read()
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            # Trailing partial line without newline: leave untouched for next pass!
            continue
        complete_bytes = chunk[: last_nl + 1]
        new_cursor[fn] = prev_off + last_nl + 1
        for raw_ln in complete_bytes.decode("utf-8", errors="replace").split("\n"):
            if not raw_ln.strip():
                continue
            try:
                event = json.loads(raw_ln)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events, new_cursor


def parse_utc_timestamp(value: object) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        timestamp = dt.datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=dt.timezone.utc)
        return timestamp.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def replay_ticket_records(inbox_records, *, log_dir=None, local_events=None) -> dict:
    active = {}
    ticket_event_ids = {}
    seen_event_ids: set[str] = set()
    legacy_tids = set()
    for record in inbox_records:
        if not isinstance(record, dict) or not (tid := record.get("ticket_id")):
            continue
        op = record.get("op")
        if op == "RESOLVE":
            active.pop(tid, None)
            ticket_event_ids.pop(tid, None)
            legacy_tids.discard(tid)
            continue
        if op not in ("OPEN", "UPDATE"):
            continue

        key = "event_ids" if op == "OPEN" else "added_event_ids"
        added = [str(eid) for eid in (record.get(key) or []) if eid is not None and str(eid)]
        seen_event_ids.update(added)
        fingerprint = record.get("fingerprint") or ""
        if op == "OPEN":
            created_at = record.get("created_at") or ""
            first_seen_at = record.get("first_seen_at") or created_at
            active[tid] = {
                "ticket_id": tid,
                "canonical_code": record.get("canonical_code") or record.get("summary_code") or "",
                "severity": record.get("severity") or "MEDIUM",
                "fingerprint": fingerprint,
                "fingerprints": set(),
                "event_ids": [],
                "first_seen_at": first_seen_at,
                "last_seen_at": record.get("last_seen_at") or first_seen_at,
                "created_at": created_at,
                **{field: list(record.get(field) or []) for field in ("components", "anomaly_types", "repo_hashes")},
                **{field: record.get(field) or "" for field in ("title_zh", "reason_zh", "suggestion_zh")},
                "pending_notifications": [],
            }
            ticket_event_ids[tid] = set()
            if fingerprint:
                legacy_tids.discard(tid)
            else:
                legacy_tids.add(tid)
        if tid not in active:
            continue

        ticket = active[tid]
        if fingerprint:
            ticket["fingerprints"].add(fingerprint)
        for eid in added:
            if eid not in ticket_event_ids[tid]:
                ticket_event_ids[tid].add(eid)
                ticket["event_ids"].append(eid)
        ticket["occurrence_count"] = len(ticket["event_ids"])
        if op == "UPDATE":
            last_seen = parse_utc_timestamp(record.get("last_seen_at"))
            current = parse_utc_timestamp(ticket["last_seen_at"])
            if last_seen is not None and (current is None or last_seen > current):
                ticket["last_seen_at"] = record["last_seen_at"]
        if nid := record.get("notification_id"):
            ticket["pending_notifications"].append({
                "notification_id": nid,
                "kind": "initial" if op == "OPEN" else "reminder",
            })

    needed = {eid for tid in legacy_tids for eid in ticket_event_ids[tid]}
    if local_events is None:
        local_events = lookup_local_events(needed, log_dir=log_dir) if needed and log_dir is not None else {}
    for tid in legacy_tids:
        active[tid]["fingerprints"].update(
            alert_fingerprint(local_events[eid]) for eid in ticket_event_ids[tid] if eid in local_events
        )

    by_fingerprint = {}
    for tid, ticket in active.items():
        fingerprints = ticket["fingerprints"]
        ticket["fingerprint"] = next(iter(fingerprints)) if len(fingerprints) == 1 else ""
        by_fingerprint.update(dict.fromkeys(fingerprints, tid))
    return {
        "active_tickets": active,
        "active_open_event_ids": {eid for ticket_ids in ticket_event_ids.values() for eid in ticket_ids},
        "active_by_fingerprint": by_fingerprint,
        "seen_event_ids": seen_event_ids,
    }
