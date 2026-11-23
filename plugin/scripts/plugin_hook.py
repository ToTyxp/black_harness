#!/usr/bin/env python3
"""Host lifecycle telemetry and explicit PreToolUse denials."""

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
    CODEX_SENSITIVE_PATHS, COORDINATOR_ONLY_SINGLE, HOST_COMMANDS, authenticate_session, host_protected_roots,
    is_workspace_autopilot_fast, is_workspace_paused_fast,
)
from guards.shell_guard import (
    _SHELLS, _gc_applies, _path_operands, cd_destination, expand_path, host_command_denial,
    is_trusted_coordinator_bbx_command, locked_bbx_command_denial, path_forms, sensitive_path,
    split_flat_commands,
)
from guards.shell_guard import host_removal as _host_removal

from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
    post_tool_diagnostic, post_tool_exit,
)

QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)
AUTOPILOT_PROMPT = (
    "[BBX Autopilot ON] 保留计划 Proceed 首锚点与 merge-main 尾锚点；"
    "对带明确推荐倾向的常规中间决策，请直接在正文说明所选推荐方案并继续推进；"
    "无推荐倾向的跨盒复用抉择正常调用 ask_question 交用户拍板。"
)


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


def handle_pre_invocation(payload: dict) -> None:
    if authenticate_session(payload)[0] == "coordinator" and is_workspace_autopilot_fast(primary_workspace(payload)):
        emit_json_and_exit({"injectSteps": [{"systemMessage": {"systemMessage": AUTOPILOT_PROMPT}}]})
    emit_json_and_exit({})


def recommended_answers(questions: object) -> list[str]:
    if not isinstance(questions, list) or not questions:
        return []
    answers = []
    for question in questions:
        options = question.get("options") if isinstance(question, dict) else None
        if not isinstance(options, list):
            return []
        answer = next((option for option in options if isinstance(option, str)
                       and option.casefold().startswith("(recommended)")), None)
        if answer is None:
            return []
        answers.append(answer)
    return answers


def autopilot_command_policy(command: str, cwd: str) -> tuple[str, bool]:
    """Keep host escalations denied and landing commands subject to confirmation."""
    confirm = False
    for argv, operands in split_flat_commands(command):
        words = [expand_path(word) for word in operands]
        names = {os.path.basename(word) for word in words}
        if names & (COORDINATOR_ONLY_SINGLE | {"merge-main"}) or ("gc" in words and _gc_applies(words)):
            confirm = True
        if not argv:
            # Inline shell code is opaque to the flat command guard.
            confirm |= bool(names & _SHELLS)
            continue
        program, *args = map(expand_path, argv)
        program = os.path.basename(program)
        if program in HOST_COMMANDS or (
            program == "rm" and any(host_removal(path, cwd) for path in _path_operands(args))
        ):
            return "Host escalation or destructive removal requires manual execution.", False
        if program == "cd":
            cwd = os.path.join(cwd, cd_destination(args))
    return "", confirm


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
    err_str = str(payload.get("error") or "").strip()

    response = payload.get("toolResponse")
    reported_exit = post_tool_exit(response, payload.get("exitCode"))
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
