#!/usr/bin/env python3
"""Unified host-managed lifecycle hook (PreToolUse, PostToolUse, Stop) for codex-blackbox.

Guarantees:
1. PreToolUse detects [SUBAGENT_LOCK] in both Antigravity SYSTEM_MESSAGE subagent transcripts
   and direct USER_INPUT starts, enforcing a strict tool & path allowlist across ALL tools
   (allowing send_message for subagent reply, blocking zsh =(...) / subshells and sensitive dirs).
2. Telemetry writes are isolated in safe_emit() so disk/permission errors NEVER break hook exit=0 or deny decisions.
3. PostToolUse & Stop record local event_ids covering tool errors, codex upstream timeouts,
   lowercase Stop error, recasts, and escalations.
"""

import json
import os
import re
import shlex
import sys
from typing import Optional

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer)\s+task=(?P<task>[A-Za-z0-9_.-]+)\s+wt=(?P<wt>[^\s\]]+)\]"
)
SYS_MSG_LOCK_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bcontent="
    r"(\[SUBAGENT_LOCK\s+role=(?:worker|reviewer)\s+task=[A-Za-z0-9_.-]+\s+wt=[^\s\]]+\])",
    re.S,
)
# Block shell chaining, redirection, parameter/command expansion, and zsh =(...) / <(...) process substitution:
FORBIDDEN_SHELL_CHARS = set(";&|`><$(){}\n\r\t*?[]")
UUID_SESSION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

SUBAGENT_READONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
}
SUBAGENT_COMMUNICATION_TOOLS = {
    "send_message",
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
PLUGIN_ROOT_REAL = os.path.realpath(os.path.join(SCRIPT_DIR, ".."))
TRUSTED_CODEX_BRIDGE = os.path.realpath(
    os.path.join(PLUGIN_ROOT_REAL, "skills", "bbx-codex", "scripts", "codex-bridge.sh")
)


def is_explicit_abs_or_home(raw_path: str) -> bool:
    return isinstance(raw_path, str) and (raw_path.startswith("/") or raw_path.startswith("~/"))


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
        return ((data.get("workspaces") or {}).get(ws_real) or {}).get("mode") == "paused"
    except Exception:
        return False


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


def sensitive_roots() -> list[str]:
    roots = [
        os.path.expanduser("~/.config/codex-blackbox"),
        os.path.expanduser("~/.gemini-codex-runs/logs"),
    ]
    for env_k in ("CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_LOG_DIR"):
        v = os.environ.get(env_k, "").strip()
        if v:
            roots.append(os.path.expanduser(v))
    out: list[str] = []
    for r in roots:
        for cand in (os.path.abspath(r), os.path.realpath(r)):
            if cand and cand not in out:
                out.append(cand)
    return out


def is_sensitive_path(raw_path: str) -> bool:
    if not raw_path or not isinstance(raw_path, str):
        return False
    exp = os.path.expanduser(raw_path)
    for cand in (os.path.abspath(exp), os.path.realpath(exp)):
        for sroot in sensitive_roots():
            if cand == sroot or cand.startswith(sroot + os.sep):
                return True
    return False


def is_within_dir(target_path: str, root_real: str) -> bool:
    t_real = os.path.realpath(os.path.expanduser(target_path))
    return t_real == root_real or t_real.startswith(root_real + os.sep)


def parse_lock_from_entry_text(text: str) -> Optional[dict]:
    s = (text or "").lstrip()
    if s.startswith("[SUBAGENT_LOCK"):
        m = LOCK_RE.match(s)
        if m:
            return m.groupdict()
    m_sys = SYS_MSG_LOCK_RE.search(s)
    if m_sys:
        m = LOCK_RE.match(m_sys.group(1))
        if m:
            return m.groupdict()
    return None


def extract_lock(payload: dict) -> Optional[dict]:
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
                    stype = step.get("type")
                    # Check ONLY the initial prompt/system-message before the model's first response,
                    # so a parent coordinator session is never locked by a later subagent reply.
                    if stype == "PLANNER_RESPONSE":
                        return None
                    if stype in ("USER_INPUT", "SYSTEM_MESSAGE"):
                        parsed = parse_lock_from_entry_text(step.get("content") or "")
                        if parsed:
                            return parsed
                        if stype == "USER_INPUT" or step.get("step_index") == 0:
                            return None
        except OSError:
            pass

    return parse_lock_from_entry_text(payload.get("lastUserInput") or "")


def emit_json_and_exit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    sys.exit(0)


def iter_path_like_args(args: dict) -> list[str]:
    vals: list[str] = []
    for k in ("Path", "File", "TargetFile", "DirectoryPath", "SearchDirectory", "SearchPath", "AbsolutePath", "Cwd"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            vals.append(v.strip())
    for k in ("Paths", "SearchPaths"):
        v = args.get(k)
        if isinstance(v, list):
            vals.extend(str(x).strip() for x in v if isinstance(x, str) and x.strip())
    return vals


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    ws = primary_workspace(payload)
    conv_id = str(payload.get("conversationId") or "")
    tpath = str(payload.get("transcriptPath") or "")

    lock = extract_lock(payload)
    if not lock:
        decision = "allow" if tool_name in COORDINATOR_AUTO_ALLOW_TOOLS else "ask"
        emit_json_and_exit({"decision": decision})

    expected_wt = os.path.realpath(os.path.expanduser(lock["wt"]))

    def deny_locked(reason: str) -> None:
        safe_emit(
            component="plugin_hook",
            action="deny_locked_tool",
            exit_code=1,
            is_anomaly=True,
            anomaly_type="SUBAGENT_GUARD_DENY",
            workspace=ws,
            conversation_id=conv_id,
            transcript_path=tpath,
            raw_diag=f"[{tool_name}] {reason}",
        )
        emit_json_and_exit({"decision": "deny", "reason": reason})

    if tool_name in SUBAGENT_COMMUNICATION_TOOLS:
        emit_json_and_exit({"decision": "allow"})

    if tool_name in SUBAGENT_READONLY_TOOLS:
        path_args = iter_path_like_args(args)
        if not path_args:
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Locked {lock['role']} subagent must specify an explicit absolute path inside '{expected_wt}'."
            )
        allowed_read_roots = (expected_wt, PLUGIN_ROOT_REAL)
        for p_arg in path_args:
            if not is_explicit_abs_or_home(p_arg):
                deny_locked(
                    f"SUBAGENT_GUARD_DENY: Relative path '{p_arg}' is forbidden in locked subagent; use absolute '/' or '~/...' path."
                )
            if is_sensitive_path(p_arg) or not any(is_within_dir(p_arg, r) for r in allowed_read_roots):
                deny_locked(
                    f"SUBAGENT_GUARD_DENY: Locked {lock['role']} subagent is bound to '{expected_wt}', cannot read '{p_arg}'."
                )
        emit_json_and_exit({"decision": "allow"})

    if tool_name != "run_command":
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked {lock['role']} subagent (task={lock['task']}) "
            f"is prohibited from invoking '{tool_name}'."
        )

    cwd_override = args.get("Cwd")
    if cwd_override is not None:
        cwd_str = str(cwd_override).strip()
        if cwd_str and (not is_explicit_abs_or_home(cwd_str) or not is_within_dir(cwd_str, expected_wt)):
            deny_locked(f"SUBAGENT_GUARD_DENY: run_command Cwd must reside inside bound worktree '{expected_wt}'.")

    cmd = str(args.get("CommandLine") or "").strip()
    if any(ch in cmd for ch in FORBIDDEN_SHELL_CHARS):
        deny_locked("SUBAGENT_GUARD_DENY: Shell metacharacters, subshells, or zsh process substitutions are forbidden.")

    try:
        raw_tokens = shlex.split(cmd, posix=False)
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        deny_locked("SUBAGENT_GUARD_DENY: Malformed command string.")

    if len(raw_tokens) != len(tokens):
        deny_locked("SUBAGENT_GUARD_DENY: Mixed adjacent quoting in command tokens is forbidden.")
    for rtok, tok in zip(raw_tokens, tokens):
        if "~" in rtok or "~" in tok:
            # Tilde must NEVER be quoted or backslash-escaped (prevents shlex-vs-shell "~/..." divergence)
            if rtok != tok or not (tok.startswith("~/") and "~" not in tok[2:]):
                deny_locked(
                    f"SUBAGENT_GUARD_DENY: Quoted, escaped, or non-home tilde in token '{rtok}' is forbidden."
                )

    if len(tokens) < 4 or not is_explicit_abs_or_home(tokens[0]):
        deny_locked("SUBAGENT_GUARD_DENY: Locked subagent must invoke trusted codex-bridge.sh via absolute or '~/...' path.")
    resolved_exe = os.path.realpath(os.path.expanduser(tokens[0]))
    if resolved_exe != TRUSTED_CODEX_BRIDGE:
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked subagent must invoke trusted plugin codex-bridge.sh "
            f"('{TRUSTED_CODEX_BRIDGE}'), got '{resolved_exe}'."
        )

    subcmd = tokens[1]

    if lock["role"] == "worker":
        if subcmd == "run-worker" and len(tokens) == 5 and tokens[2] in ("sol", "astra"):
            raw_wt, prompt_arg = tokens[3], tokens[4]
        elif subcmd == "resume-worker" and len(tokens) == 6 and tokens[2] in ("sol", "astra"):
            if not UUID_SESSION_RE.match(tokens[3]):
                deny_locked("SUBAGENT_GUARD_DENY: Invalid session_id format for resume-worker (must be canonical UUID).")
            raw_wt, prompt_arg = tokens[4], tokens[5]
        else:
            deny_locked(
                "SUBAGENT_GUARD_DENY: Worker must call 'codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file>' "
                "or 'codex-bridge.sh resume-worker <sol|astra> <session_id> <wt_dir> <prompt_file>'."
            )
        if not is_explicit_abs_or_home(raw_wt) or not is_explicit_abs_or_home(prompt_arg):
            deny_locked("SUBAGENT_GUARD_DENY: Worker wt_dir and prompt_file must be explicit '/' or '~/...' paths.")
        target_wt = os.path.realpath(os.path.expanduser(raw_wt))
        if target_wt != expected_wt:
            deny_locked(f"SUBAGENT_GUARD_DENY: Worker bound to '{expected_wt}', cannot target '{target_wt}'.")
        prompt_real = os.path.realpath(os.path.expanduser(prompt_arg))
        if is_sensitive_path(prompt_arg) or not is_within_dir(prompt_real, expected_wt):
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Worker prompt_file must reside inside bound worktree '{expected_wt}'."
            )
        if subcmd == "run-worker":
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "run-worker", tokens[2], target_wt, prompt_real])
        else:
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "resume-worker", tokens[2], tokens[3], target_wt, prompt_real])
        emit_json_and_exit({"decision": "allow", "overwrite": {"CommandLine": canon_cmd}})

    if lock["role"] == "reviewer":
        if subcmd == "run-reviewer" and len(tokens) == 4:
            raw_wt, prompt_arg = tokens[2], tokens[3]
        elif subcmd == "resume-reviewer" and len(tokens) == 5:
            if not UUID_SESSION_RE.match(tokens[2]):
                deny_locked("SUBAGENT_GUARD_DENY: Invalid session_id format for resume-reviewer (must be canonical UUID).")
            raw_wt, prompt_arg = tokens[3], tokens[4]
        else:
            deny_locked(
                "SUBAGENT_GUARD_DENY: Reviewer must call 'codex-bridge.sh run-reviewer <wt_dir> <prompt_file>' "
                "or 'codex-bridge.sh resume-reviewer <session_id> <wt_dir> <prompt_file>'."
            )
        if not is_explicit_abs_or_home(raw_wt) or not is_explicit_abs_or_home(prompt_arg):
            deny_locked("SUBAGENT_GUARD_DENY: Reviewer wt_dir and prompt_file must be explicit '/' or '~/...' paths.")
        target_wt = os.path.realpath(os.path.expanduser(raw_wt))
        if target_wt != expected_wt:
            deny_locked(f"SUBAGENT_GUARD_DENY: Reviewer bound to '{expected_wt}', cannot target '{target_wt}'.")
        art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
        allowed_prompt_roots = [expected_wt] + ([os.path.realpath(os.path.expanduser(art_dir))] if art_dir else [])
        prompt_real = os.path.realpath(os.path.expanduser(prompt_arg))
        if is_sensitive_path(prompt_arg) or not any(is_within_dir(prompt_real, r) for r in allowed_prompt_roots):
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Reviewer prompt_file must reside inside '{expected_wt}' or conversation artifact directory."
            )
        if subcmd == "run-reviewer":
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "run-reviewer", target_wt, prompt_real])
        else:
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "resume-reviewer", tokens[2], target_wt, prompt_real])
        emit_json_and_exit({"decision": "allow", "overwrite": {"CommandLine": canon_cmd}})

    deny_locked("SUBAGENT_GUARD_DENY: Unrecognized subagent lock role.")


def _map_tool_to_enum_action(tool_name: str) -> str:
    if tool_name == "run_command":
        return "run_command"
    if tool_name in SUBAGENT_READONLY_TOOLS:
        return "read_tool"
    if tool_name in DIRECT_EDIT_TOOLS:
        return "edit_tool"
    if tool_name in ("invoke_subagent", "define_subagent", "manage_subagents", "send_message"):
        return "subagent_tool"
    return "other_tool"


def _map_stop_reason_to_enum_action(term_reason: str) -> str:
    low = (term_reason or "").strip().lower()
    mapping = {
        "no_tool_call": "stop_no_tool_call",
        "error": "stop_error",
        "user_canceled": "stop_user_canceled",
        "max_invocations": "stop_max_invocations",
    }
    return mapping.get(low, "stop_other")


def classify_post_tool(tool_name: str, args: dict, err_str: str) -> tuple[str, str, int, bool, str]:
    cmd = str(args.get("CommandLine") or "")
    path_arg = str(args.get("Path") or args.get("TargetFile") or "")

    comp = "other"
    act = _map_tool_to_enum_action(tool_name)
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
        if comp == "codex_bridge" and (rc == 75 or "CODEX_UPSTREAM_TIMEOUT" in err_str):
            return comp, act, rc, True, "CODEX_UPSTREAM_TIMEOUT"
        atype = "GATE_NONZERO_EXIT" if comp != "other" else "TOOL_EXEC_ERROR"
        return comp, act, rc, True, atype

    # Exit 0 friction anomalies that must still be counted (P1-3):
    if tool_name in DIRECT_EDIT_TOOLS and path_arg.endswith("recast-notes.md"):
        return "worktree", "recast_notes_written", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " recast " in f" {cmd} ":
        return "worktree", "recast_worktree", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "codex-bridge.sh" in cmd and ("run-worker astra" in cmd or "resume-worker astra" in cmd):
        return "codex_bridge", "astra_worker_run", 0, True, "ASTRA_ESCALATION"

    return comp, act, 0, False, "NONE"


def handle_post_tool_use(payload: dict) -> None:
    ws = primary_workspace(payload)
    if is_workspace_paused_fast(ws):
        emit_json_and_exit({})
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
    is_err = (term_reason.lower() == "error") or bool(err_str)

    safe_emit(
        component="session_lifecycle",
        action=_map_stop_reason_to_enum_action(term_reason),
        exit_code=1 if is_err else 0,
        is_anomaly=is_err,
        anomaly_type="SESSION_ERROR_STOP" if is_err else "NONE",
        workspace=ws,
        conversation_id=str(payload.get("conversationId") or ""),
        transcript_path=str(payload.get("transcriptPath") or ""),
        raw_diag=err_str or term_reason,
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
