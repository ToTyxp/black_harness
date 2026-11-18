#!/usr/bin/env python3
"""Unified host-managed lifecycle hook (PreToolUse, PostToolUse, Stop) for codex-blackbox.

Guarantees:
1. PreToolUse enforces strict tool allowlist on [SUBAGENT_LOCK] sessions across ALL tool names.
2. Telemetry writes are isolated in safe_emit() so disk/permission errors NEVER break hook exit=0 or deny decisions.
3. PostToolUse & Stop record local event_ids covering tool errors, lowercase Stop error, recasts, and escalations.
"""

import json
import os
import re
import shlex
import sys

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer)\s+task=(?P<task>[A-Za-z0-9_.-]+)\s+wt=(?P<wt>[^\s\]]+)\]"
)
FORBIDDEN_SHELL_CHARS = set(";&|`><\n\r")
SUBAGENT_READONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
}
DIRECT_EDIT_TOOLS = {
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}
COORDINATOR_AUTO_ALLOW_TOOLS = (
    SUBAGENT_READONLY_TOOLS
    | DIRECT_EDIT_TOOLS
    | {
        "invoke_subagent",
        "define_subagent",
        "manage_subagents",
        "send_message",
        "manage_task",
        "ask_question",
        "search_web",
        "search_marketplace",
        "list_plugin_accounts",
        "schedule",
        "run_workflow",
        "swarm",
    }
)
TRUSTED_CODEX_BRIDGE = os.path.realpath(
    os.path.join(SCRIPT_DIR, "..", "skills", "codex-dispatch", "scripts", "codex-bridge.sh")
)


def safe_emit(**kwargs) -> None:
    try:
        import telemetry_store
        telemetry_store.append_event(**kwargs)
    except Exception:
        # Telemetry failure must NEVER cause a hook crash or bypass a security decision
        pass


def primary_workspace(payload: dict) -> str:
    ws = payload.get("workspacePaths") or []
    if ws and isinstance(ws, list):
        return str(ws[0])
    return str(payload.get("cwd") or "")


def extract_lock(payload: dict):
    last_input = (payload.get("lastUserInput") or "").lstrip()
    if last_input.startswith("[SUBAGENT_LOCK"):
        m = LOCK_RE.search(last_input)
        if m:
            return m.groupdict()

    transcript_path = payload.get("transcriptPath") or ""
    if transcript_path and os.path.isfile(transcript_path):
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="ignore") as f:
                for _ in range(15):
                    line = f.readline()
                    if not line:
                        break
                    try:
                        step = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if step.get("type") == "USER_INPUT":
                        content = (step.get("content") or "").lstrip()
                        if content.startswith("[SUBAGENT_LOCK"):
                            m = LOCK_RE.search(content)
                            if m:
                                return m.groupdict()
                        break
        except OSError:
            pass
    return None


def emit_json_and_exit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    sys.exit(0)


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    ws = primary_workspace(payload)
    conv_id = str(payload.get("conversationId") or "")
    tpath = str(payload.get("transcriptPath") or "")

    lock = extract_lock(payload)
    if not lock:
        # Unlocked coordinator session: allow built-in workspace/agent tools, preserve ask/cache on shell & external MCP tools
        decision = "allow" if tool_name in COORDINATOR_AUTO_ALLOW_TOOLS else "ask"
        emit_json_and_exit({"decision": decision})

    def deny_locked(reason: str) -> None:
        safe_emit(
            component="plugin_hook",
            action=f"deny_{tool_name}",
            exit_code=1,
            is_anomaly=True,
            anomaly_type="SUBAGENT_GUARD_DENY",
            workspace=ws,
            conversation_id=conv_id,
            transcript_path=tpath,
            raw_diag=reason,
        )
        emit_json_and_exit({"decision": "deny", "reason": reason})

    if tool_name in SUBAGENT_READONLY_TOOLS:
        emit_json_and_exit({"decision": "allow"})

    if tool_name != "run_command":
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked {lock['role']} subagent (task={lock['task']}) "
            f"is prohibited from invoking '{tool_name}'."
        )

    cmd = str(args.get("CommandLine") or "").strip()
    if any(ch in cmd for ch in FORBIDDEN_SHELL_CHARS) or "$(" in cmd:
        deny_locked("SUBAGENT_GUARD_DENY: Shell chaining, redirection, or subshells are forbidden.")

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        deny_locked("SUBAGENT_GUARD_DENY: Malformed command string.")

    if len(tokens) < 4:
        deny_locked("SUBAGENT_GUARD_DENY: Locked subagent may only invoke trusted codex-bridge.sh.")
    resolved_exe = os.path.realpath(os.path.expanduser(tokens[0]))
    if resolved_exe != TRUSTED_CODEX_BRIDGE:
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked subagent must invoke trusted plugin codex-bridge.sh "
            f"('{TRUSTED_CODEX_BRIDGE}'), got '{resolved_exe}'."
        )

    subcmd = tokens[1]
    expected_wt = os.path.realpath(lock["wt"])

    if lock["role"] == "worker":
        if subcmd != "run-worker" or len(tokens) != 5 or tokens[2] not in ("sol", "astra"):
            deny_locked("SUBAGENT_GUARD_DENY: Worker must call 'codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file>'.")
        target_wt = os.path.realpath(tokens[3])
        if target_wt != expected_wt:
            deny_locked(f"SUBAGENT_GUARD_DENY: Worker bound to '{expected_wt}', cannot target '{target_wt}'.")
        emit_json_and_exit({"decision": "allow"})

    if lock["role"] == "reviewer":
        if subcmd != "run-reviewer" or len(tokens) != 4:
            deny_locked("SUBAGENT_GUARD_DENY: Reviewer must call 'codex-bridge.sh run-reviewer <wt_dir> <prompt_file>'.")
        target_wt = os.path.realpath(tokens[2])
        if target_wt != expected_wt:
            deny_locked(f"SUBAGENT_GUARD_DENY: Reviewer bound to '{expected_wt}', cannot target '{target_wt}'.")
        emit_json_and_exit({"decision": "allow"})

    deny_locked("SUBAGENT_GUARD_DENY: Unrecognized subagent lock role.")


def classify_post_tool(tool_name: str, args: dict, err_str: str) -> tuple[str, str, int, bool, str]:
    cmd = str(args.get("CommandLine") or "")
    path_arg = str(args.get("Path") or args.get("TargetFile") or "")

    comp = "other"
    act = tool_name
    if tool_name == "run_command":
        for key, cname in (
            ("codex-bridge.sh", "codex_bridge"),
            ("worktree.sh", "worktree"),
            ("verify-module.sh", "verify_module"),
            ("assemble-candidate.sh", "assemble_candidate"),
            ("prepare-candidate.sh", "prepare_candidate"),
            ("promote-candidate.sh", "promote_candidate"),
        ):
            if key in cmd:
                comp = cname
                break

    if err_str:
        m_rc = re.search(r"exit (?:status |code )?(\d+)", err_str, re.I)
        rc = int(m_rc.group(1)) if m_rc else 1
        atype = "GATE_NONZERO_EXIT" if comp != "other" else "TOOL_EXEC_ERROR"
        return comp, act, rc, True, atype

    # Exit 0 friction anomalies that must still be counted (P1-3):
    if tool_name in DIRECT_EDIT_TOOLS and path_arg.endswith("recast-notes.md"):
        return "worktree", "recast_notes_written", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " recast " in f" {cmd} ":
        return "worktree", "recast_worktree", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "codex-bridge.sh" in cmd and "run-worker astra" in cmd:
        return "codex_bridge", "astra_worker_run", 0, True, "ASTRA_ESCALATION"

    return comp, act, 0, False, "NONE"


def handle_post_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "tool")
    args = tool_call.get("args") or {}
    err_str = str(payload.get("error") or "").strip()

    comp, act, rc, is_anom, atype = classify_post_tool(tool_name, args, err_str)
    safe_emit(
        component=comp,
        action=act,
        exit_code=rc,
        is_anomaly=is_anom,
        anomaly_type=atype,
        workspace=primary_workspace(payload),
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=err_str,
    )
    emit_json_and_exit({})


def handle_stop(payload: dict) -> None:
    term_reason = str(payload.get("terminationReason") or "").strip()
    err_str = str(payload.get("error") or "").strip()
    is_err = (term_reason.lower() == "error") or bool(err_str)

    safe_emit(
        component="session_lifecycle",
        action=f"stop_{term_reason.lower() or 'unknown'}",
        exit_code=1 if is_err else 0,
        is_anomaly=is_err,
        anomaly_type="SESSION_ERROR_STOP" if is_err else "NONE",
        workspace=primary_workspace(payload),
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=err_str or term_reason,
    )
    # Any decision value other than "continue" permits normal stop per Stop contract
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
