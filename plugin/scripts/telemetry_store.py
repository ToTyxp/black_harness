#!/usr/bin/env python3
"""Local-only trusted telemetry store for codex-blackbox plugin.

Security invariants:
1. Raw diagnostics and local file paths are persisted ONLY to local 0600 JSONL files
   inside CODEX_BLACKBOX_LOG_DIR (default ~/.gemini-codex-runs/logs).
2. Outbound serializer `to_outbound_allowlist_record()` strips ALL raw text, stderr,
   prompts, and local paths—emitting strictly enumerated/numeric/hashed metadata.
"""

import datetime as dt
import fcntl
import hashlib
import json
import os
import uuid
from typing import Optional

VALID_COMPONENTS = {
    "plugin_hook",
    "codex_bridge",
    "worktree",
    "verify_module",
    "assemble_candidate",
    "prepare_candidate",
    "promote_candidate",
    "session_lifecycle",
    "other",
}

VALID_ANOMALY_TYPES = {
    "NONE",
    "SUBAGENT_GUARD_DENY",
    "TOOL_EXEC_ERROR",
    "GATE_NONZERO_EXIT",
    "CODEX_UPSTREAM_TIMEOUT",
    "SESSION_ERROR_STOP",
    "RECAST_ROUND",
    "ASTRA_ESCALATION",
}

VALID_ACTIONS = {
    "run_command",
    "read_tool",
    "edit_tool",
    "subagent_tool",
    "deny_locked_tool",
    "recast_notes_written",
    "recast_worktree",
    "sol_worker_run",
    "astra_worker_run",
    "squad_lead_run",
    "agile_land",
    "stop_no_tool_call",
    "stop_error",
    "stop_user_canceled",
    "stop_max_invocations",
    "stop_other",
    "other_tool",
}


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
        },
    }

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
    comp = event.get("component")
    anom = event.get("anomaly_type")
    act = event.get("action")
    safe_act = act if act in VALID_ACTIONS else "other_tool"
    return {
        "event_id": str(event["event_id"]),
        "ts_minute": str(event.get("ts_minute") or ""),
        "repo_hash": str(event.get("repo_hash") or "unknown"),
        "component": comp if comp in VALID_COMPONENTS else "other",
        "action": safe_act,
        "exit_code": int(event.get("exit_code", 0)),
        "anomaly_type": anom if anom in VALID_ANOMALY_TYPES else "TOOL_EXEC_ERROR",
        "duration_ms": int(event.get("duration_ms", 0)),
    }


def lookup_local_events(event_ids: set[str], log_dir: Optional[str] = None) -> dict[str, dict]:
    """Trusted local lookup used exclusively by Role B inside local session."""
    base = log_dir or get_log_dir()
    events_dir = os.path.join(base, "events")
    found: dict[str, dict] = {}
    if not os.path.isdir(events_dir):
        return found
    for fn in sorted(os.listdir(events_dir)):
        if not fn.endswith(".jsonl"):
            continue
        p = os.path.join(events_dir, fn)
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.endswith("\n"):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    eid = obj.get("event_id")
                    if eid in event_ids:
                        found[eid] = obj
        except OSError:
            continue
    return found
