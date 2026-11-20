#!/usr/bin/env python3
"""Host lifecycle telemetry and explicit PreToolUse denials (BBX V7.3)."""

import json
import os
import re
import subprocess
import sys
from typing import Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

RUNTIME_DIR = os.path.join(os.path.dirname(SCRIPT_DIR), "runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

PANEL_DIR = os.path.join(os.path.dirname(SCRIPT_DIR), "sidecars", "bbx_panel")
if PANEL_DIR not in sys.path:
    sys.path.insert(0, PANEL_DIR)

from hook_guard import (
    PATH_ARGS, PRIVATE_ROOTS, SUBAGENT_ROOTS, SUBAGENT_ROOT_VARS, command_denial,
    expand_path, path_forms, sensitive_path,
)
from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
)

QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer|squad_lead)"
    r"\s+task=(?P<task>[A-Za-z0-9_.-]+)"
    r"\s+wt=(?P<wt>[^\s\]]+)"
    r"(?:\s+repo=(?P<repo>[^\s\]]+))?\]"
)
SYS_MSG_LOCK_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bcontent=(" + LOCK_RE.pattern + ")"
)
SUBAGENT_ENVELOPE_RE = re.compile(r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=", re.S)

COORDINATOR_AUTO_ALLOW_TOOLS = SUBAGENT_READONLY_TOOLS | DIRECT_EDIT_TOOLS | {
    "invoke_subagent", "define_subagent", "manage_subagents", "send_message", "manage_task",
    "ask_question", "search_web", "search_marketplace", "list_plugin_accounts",
    "schedule", "run_workflow", "swarm",
}


def _common_workspace(workspace: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, check=True, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return workspace
    common_dir = os.path.normpath(os.path.join(workspace, result.stdout.rstrip("\n")))
    if os.path.basename(common_dir) == ".git":
        return os.path.realpath(os.path.dirname(common_dir))
    return workspace


def _entry_is_paused(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    paused = entry.get("paused")
    return paused if isinstance(paused, bool) else entry.get("mode") == "paused"


def is_workspace_paused_fast(workspace: str) -> bool:
    if not workspace:
        return False
    try:
        cfg_override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
        cfg_dir = os.path.realpath(os.path.expanduser(cfg_override or "~/.config/codex-blackbox"))
        st_path = os.path.join(cfg_dir, "workspace_state.json")
        if not os.path.isfile(st_path):
            return False
        ws_real = os.path.realpath(os.path.expanduser(workspace))
        with open(st_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        workspaces = data.get("workspaces") or {}
        if not isinstance(workspaces, dict) or not workspaces:
            return False
        return _entry_is_paused(workspaces.get(ws_real)) or _entry_is_paused(
            workspaces.get(_common_workspace(ws_real))
        )
    except Exception:
        return False


def safe_emit(**kwargs) -> None:
    try:
        import telemetry_store
        telemetry_store.append_event(**kwargs)
    except Exception:
        pass


def primary_workspace(payload: dict) -> str:
    ws = payload.get("workspacePaths") or []
    if ws and isinstance(ws, list):
        return str(ws[0])
    return str(payload.get("cwd") or "")


def parse_lock_from_entry_text(text: str) -> Optional[dict]:
    text = text.lstrip()
    match = LOCK_RE.match(text) or SYS_MSG_LOCK_RE.search(text)
    return match.groupdict() if match else None


def has_subagent_marker(text: str) -> bool:
    s = (text or "").lstrip()
    return bool(s.startswith("[SUBAGENT_LOCK") or SUBAGENT_ENVELOPE_RE.search(s))


def authenticate_session(payload: dict) -> Tuple[str, Optional[dict], str]:
    """Grant coordinator status only for a positively identified root session."""
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    identity = _authenticate_transcript(transcript_path) if transcript_path else None
    if identity is not None and identity[0] != "untrusted":
        return identity

    last_in = str(payload.get("lastUserInput") or "")
    direct_lock = parse_lock_from_entry_text(last_in)
    if direct_lock:
        return "locked", direct_lock, ""
    if identity is not None:
        return identity
    if has_subagent_marker(last_in):
        return "untrusted", None, "Malformed lock or unauthenticated subagent message."
    if last_in.strip():
        return "coordinator", None, ""
    return "untrusted", None, "Session transcript and user input are missing."


def _authenticate_transcript(transcript_path: str) -> Tuple[str, Optional[dict], str]:
    if not os.path.isfile(transcript_path):
        return "untrusted", None, "Session transcript is missing or unreadable."
    try:
        with open(transcript_path, encoding="utf-8") as transcript:
            for _ in range(15):
                line = transcript.readline()
                if not line:
                    break
                step = json.loads(line)
                if not isinstance(step, dict):
                    break
                kind = step.get("type")
                if kind == "PLANNER_RESPONSE":
                    break
                if kind not in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    continue
                content = str(step.get("content") or "")
                lock = parse_lock_from_entry_text(content)
                if lock:
                    return "locked", lock, ""
                if has_subagent_marker(content) or (
                    kind == "SYSTEM_MESSAGE" and "[SUBAGENT_LOCK" in content
                ):
                    return "untrusted", None, "Session transcript lacks a valid subagent lock."
                if kind == "USER_INPUT":
                    return "coordinator", None, ""
    except (OSError, ValueError):
        return "untrusted", None, "Session transcript is unreadable or malformed."
    return "untrusted", None, "Session lacks positive root USER_INPUT authentication."


def emit_json_and_exit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    sys.exit(0)


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = {key.lower(): value for key, value in (tool_call.get("args") or {}).items()}
    ws = primary_workspace(payload)
    auth_kind, _, _ = authenticate_session(payload)
    non_root = auth_kind != "coordinator"

    base_cwd = os.path.abspath(expand_path(str(payload.get("cwd") or ws or os.getcwd()), {}))
    cwd = os.path.abspath(os.path.join(base_cwd, expand_path(str(args.get("cwd") or "."), {})))
    roots = list(PRIVATE_ROOTS)
    if non_root:
        roots.extend(SUBAGENT_ROOTS)
        roots.extend(value for var in SUBAGENT_ROOT_VARS if (value := os.environ.get(var, "").strip()))
    protected = {form for root in roots for form in path_forms(expand_path(root, {}), base_cwd)}
    paths = []
    for key in PATH_ARGS & args.keys():
        values = args[key] if isinstance(args[key], list) else [args[key]]
        paths.extend(expand_path(value.strip(), {}) for value in values if isinstance(value, str) and value.strip())

    reason = ""
    if sensitive_path(cwd, base_cwd, protected) or any(sensitive_path(p, cwd, protected) for p in paths):
        reason = "Tool touches a protected path."
    elif tool_name == "run_command":
        reason = command_denial(str(args.get("commandline") or ""), cwd, protected, non_root)

    if reason:
        reason = f"SUBAGENT_GUARD_DENY: {reason}"
        safe_emit(
            component="plugin_hook",
            action="deny_locked_tool",
            exit_code=1,
            is_anomaly=True,
            anomaly_type="SUBAGENT_GUARD_DENY",
            workspace=ws,
            conversation_id=str(payload.get("conversationId") or ""),
            transcript_path=str(payload.get("transcriptPath") or ""),
            raw_diag=f"[{tool_name}] {reason}",
        )
        emit_json_and_exit({"decision": "deny", "reason": reason})

    decision = "allow" if non_root or tool_name in COORDINATOR_AUTO_ALLOW_TOOLS else "ask"
    emit_json_and_exit({"decision": decision})


def handle_post_tool_use(payload: dict) -> None:
    ws = primary_workspace(payload)
    if is_workspace_paused_fast(ws):
        emit_json_and_exit({})
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "tool")
    args = tool_call.get("args") or {}
    err_str = str(payload.get("error") or "").strip()

    response = payload.get("toolResponse")
    reported_exit = response["exitCode"] if isinstance(response, dict) and "exitCode" in response else payload.get("exitCode")
    comp, act, rc, is_anom, atype = classify_post_tool(tool_name, args, err_str, reported_exit)
    safe_emit(
        component=comp,
        action=act,
        exit_code=rc,
        is_anomaly=is_anom,
        anomaly_type=atype,
        workspace=ws,
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=err_str,
    )
    emit_json_and_exit({})


def handle_stop(payload: dict) -> None:
    ws = primary_workspace(payload)
    if is_workspace_paused_fast(ws):
        emit_json_and_exit({"decision": "stop"})
    term_reason = str(payload.get("terminationReason") or "").strip()
    err_str = str(payload.get("error") or "").strip()
    raw_diag = err_str or term_reason
    quota_error = bool(QUOTA_ERROR.search(raw_diag))
    is_err = term_reason.lower() == "error" or bool(err_str) or quota_error
    is_anomaly = is_err and not quota_error

    safe_emit(
        component="session_lifecycle",
        action=_map_stop_reason_to_enum_action("error" if quota_error else term_reason),
        exit_code=1 if is_err else 0,
        is_anomaly=is_anomaly,
        anomaly_type="SESSION_ERROR_STOP" if is_anomaly else "NONE",
        workspace=ws,
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=raw_diag,
    )
    emit_json_and_exit({"decision": "stop"})


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        emit_json_and_exit({"decision": "allow"})
    try:
        payload = json.loads(raw)
    except Exception:
        emit_json_and_exit({"decision": "allow"})

    event = str(payload.get("hookEventName") or "")
    if event == "PreToolUse":
        handle_pre_tool_use(payload)
    elif event == "PostToolUse":
        handle_post_tool_use(payload)
    elif event == "Stop":
        handle_stop(payload)
    else:
        emit_json_and_exit({})


if __name__ == "__main__":
    main()
