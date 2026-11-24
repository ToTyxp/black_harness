#!/usr/bin/env python3
"""Host lifecycle telemetry and explicit PreToolUse denials."""

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess as subprocess  # Preserve the pause lookup's subprocess patch point.
import sys

PLUGIN_DIR = Path(__file__).resolve().parents[1]
for source_dir in (PLUGIN_DIR, PLUGIN_DIR / "scripts", PLUGIN_DIR / "runtime"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

from guards.policy import (
    BBX_CONFIG_ROOT, CODEX_SENSITIVE_PATHS, authenticate_session, host_protected_roots,
    is_workspace_autopilot_fast, is_workspace_paused_fast,
)
from guards.shell_guard import (
    autopilot_command_policy, expand_path, host_command_denial,
    is_trusted_coordinator_bbx_command, locked_bbx_command_denial,
    path_forms, sensitive_path,
)
from guards.shell_guard import host_removal as _host_removal

from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
    post_tool_diagnostic, post_tool_exit,
)
from bbx_schema import _atomic_write_json

QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)
AUTOPILOT_PROMPT = (
    "[BBX Autopilot ON] 保留计划 Proceed 首锚点与 merge-main 尾锚点；"
    "对带明确推荐倾向的常规中间决策，请直接在正文说明所选推荐方案并继续推进；"
    "无推荐倾向的跨盒复用抉择正常调用 ask_question 交用户拍板。"
)
AUTOPILOT_OFF_PROMPT = (
    "[BBX Autopilot OFF] 全自动推荐模式已关闭；中间决策请正常调用 ask_question 交用户拍板。"
)
PRE_INVOCATION_STATE_LIMIT = 64


COORDINATOR_AUTO_ALLOW_TOOLS = SUBAGENT_READONLY_TOOLS | DIRECT_EDIT_TOOLS | {
    "invoke_subagent", "define_subagent", "manage_subagents", "send_message", "manage_task",
    "ask_question", "search_web", "search_marketplace", "list_plugin_accounts",
    "schedule", "run_workflow", "swarm",
}


def host_removal(path: str, cwd: str) -> bool:
    return _host_removal(path, cwd, home=os.path.expanduser("~"))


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


def emit_json_and_exit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    sys.exit(0)


PATH_ARGS = {
    "path", "file", "targetfile", "directorypath", "searchdirectory", "searchpath",
    "absolutepath", "filepath", "paths", "searchpaths", "filepaths",
}


def _read_pre_invocation_state(path: str) -> dict[str, bool]:
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                state = json.load(stream)
            if isinstance(state, dict) and all(isinstance(value, bool) for value in state.values()):
                return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _record_pre_invocation_state(session_key: str, autopilot: bool) -> bool:
    previous = False
    try:
        override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
        config_dir = os.path.realpath(os.path.expanduser(override or BBX_CONFIG_ROOT))
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        path = os.path.join(config_dir, "pre_invocation_state.json")
        # Keep the lock on a separate inode because the cache is replaced on write.
        lock_path = os.path.join(config_dir, ".pre_invocation_state.lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read_pre_invocation_state(path)
            previous = state.get(session_key, False)
            if (previous == autopilot and len(state) <= PRE_INVOCATION_STATE_LIMIT
                    and next(reversed(state), None) == session_key):
                return previous
            state.pop(session_key, None)
            state[session_key] = autopilot
            if len(state) > PRE_INVOCATION_STATE_LIMIT:
                state = dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:])
            _atomic_write_json(path, state)
    except (OSError, ValueError):
        pass
    return previous


def handle_pre_invocation(payload: dict) -> None:
    if authenticate_session(payload)[0] != "coordinator":
        emit_json_and_exit({})

    workspace = primary_workspace(payload)
    session_key = (str(payload.get("conversationId") or "").strip()
                   or str(payload.get("transcriptPath") or "").strip())
    paused = bool(session_key) and is_workspace_paused_fast(workspace)
    autopilot = not paused and is_workspace_autopilot_fast(workspace)
    previous = _record_pre_invocation_state(session_key, autopilot) if session_key else False

    if not paused and autopilot != previous:
        message = AUTOPILOT_PROMPT if autopilot else AUTOPILOT_OFF_PROMPT
        emit_json_and_exit({"injectSteps": [{"systemMessage": {"systemMessage": message}}]})
    emit_json_and_exit({})


def recommended_answers(questions: object) -> list[str]:
    if not isinstance(questions, list) or not questions:
        return []
    answers = []
    for question in questions:
        options = question.get("options") if isinstance(question, dict) else None
        if not isinstance(options, list):
            return []
        recommended = [option for option in options if isinstance(option, str)
                       and option.casefold().startswith("(recommended)")]
        if len(recommended) != 1:
            return []
        answers.append(recommended[0])
    return answers


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = {key.lower(): value for key, value in (tool_call.get("args") or {}).items()}
    ws = primary_workspace(payload)
    auth_kind, lock, _ = authenticate_session(payload)
    non_root = auth_kind != "coordinator"
    autopilot = not non_root and is_workspace_autopilot_fast(ws)

    base_cwd = os.path.join(os.getcwd(), expand_path(str(payload.get("cwd") or ws or ".")))
    raw_cwd = os.path.join(base_cwd, expand_path(str(args.get("cwd") or ".")))
    protected_roots = host_protected_roots(non_root)
    if autopilot:
        protected_roots += CODEX_SENSITIVE_PATHS
    protected = {
        form for root in protected_roots for form in path_forms(expand_path(root), base_cwd)
    }
    paths = []
    for key in PATH_ARGS & args.keys():
        values = args[key] if isinstance(args[key], list) else [args[key]]
        paths.extend(expand_path(value.strip()) for value in values if isinstance(value, str) and value.strip())

    reason = ""
    command = str(args.get("commandline") or "")
    if sensitive_path(raw_cwd, "", protected) or any(sensitive_path(p, raw_cwd, protected) for p in paths):
        reason = "Tool touches a protected path."
    elif tool_name == "run_command":
        if non_root:
            reason = locked_bbx_command_denial(command, raw_cwd, lock)
        if not reason:
            reason = host_command_denial(command, raw_cwd, protected, non_root, home=os.path.expanduser("~"))

    confirm = False
    if not reason and autopilot and tool_name == "run_command":
        reason, confirm = autopilot_command_policy(command, raw_cwd)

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

    if autopilot and tool_name == "run_command":
        emit_json_and_exit({"decision": "ask" if confirm else "allow"})
    if autopilot and tool_name == "ask_question":
        answers = recommended_answers(args.get("questions"))
        if answers:
            safe_emit(
                component="plugin_hook", action="autopilot_recommended", exit_code=0,
                is_anomaly=False, anomaly_type="NONE", workspace=ws,
                conversation_id=str(payload.get("conversationId") or ""),
                transcript_path=str(payload.get("transcriptPath") or ""),
            )
            summary = "；".join(answers)
            emit_json_and_exit({
                "decision": "deny",
                "reason": ("BBX_AUTOPILOT_RECOMMENDED: 全自动推荐模式已启用，已自动选择推荐项："
                           f"{summary}。请在回复中简述所采纳项并直接继续执行。"),
            })
        emit_json_and_exit({"decision": "allow"})

    auto_allow = non_root or tool_name in COORDINATOR_AUTO_ALLOW_TOOLS or (
        tool_name == "run_command" and is_trusted_coordinator_bbx_command(command, raw_cwd)
    )
    decision = "allow" if auto_allow else "ask"
    emit_json_and_exit({"decision": decision})


def handle_post_tool_use(payload: dict) -> None:
    ws = primary_workspace(payload)
    if is_workspace_paused_fast(ws):
        emit_json_and_exit({})
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "tool")
    args = tool_call.get("args") or {}
    base_cwd = os.path.join(os.getcwd(), expand_path(str(payload.get("cwd") or ws or ".")))
    lower_args = {key.lower(): value for key, value in args.items()}
    raw_cwd = os.path.join(base_cwd, expand_path(str(lower_args.get("cwd") or ".")))
    err_str = str(payload.get("error") or "").strip()

    response = payload.get("toolResponse")
    reported_exit = post_tool_exit(response, payload.get("exitCode"))
    comp, act, rc, is_anom, atype = classify_post_tool(tool_name, args, err_str, reported_exit, cwd=raw_cwd)
    safe_emit(
        component=comp,
        action=act,
        exit_code=rc,
        is_anomaly=is_anom,
        anomaly_type=atype,
        workspace=ws,
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=err_str or (post_tool_diagnostic(response) if rc else ""),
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
    if event == "PreInvocation":
        handle_pre_invocation(payload)
    elif event == "PreToolUse":
        handle_pre_tool_use(payload)
    elif event == "PostToolUse":
        handle_post_tool_use(payload)
    elif event == "Stop":
        handle_stop(payload)
    else:
        emit_json_and_exit({})


if __name__ == "__main__":
    main()
