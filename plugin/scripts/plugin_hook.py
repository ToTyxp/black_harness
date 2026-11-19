#!/usr/bin/env python3
"""Unified host-managed lifecycle hook (PreToolUse, PostToolUse, Stop) for codex-blackbox V7.0.

Guarantees:
1. Positive Coordinator Authentication (Default-Deny Non-Root Sessions):
   - Grants coordinator privileges ONLY when the session is positively verified as a root user
     session (no [SUBAGENT_LOCK] header, and when transcriptPath is supplied, readable step 0
     is an explicit USER_INPUT without a <SYSTEM_MESSAGE> subagent spawn envelope).
   - Unreadable transcripts, malformed lock headers, or unauthenticated subagent sessions
     Fail-Closed (`deny` all writes, privilege escalations, and human receipt commands).
2. Supports 3 locked subagent roles (`worker`, `reviewer`, `squad_lead`) with strict path & command allowlists:
   - `squad_lead` may edit ONLY `<bound_wt>/.task-tmp/*` (for `dispatch.json`), read `<bound_wt>`/`<bound_repo>`,
     and invoke ONLY trusted `runtime/codex-bridge.sh` (`run-worker`/`resume-worker`) and
     `runtime/worktree.sh` (`import-steps`/`recast`/`commit-from-host`/`land-agile`) on bound targets.
   - NO subagent can ever invoke `record-receipt.py human` or `bbx_ctl.py approve-candidate`.
3. Telemetry writes are isolated in safe_emit() so disk/permission errors NEVER break hook exit=0 or deny decisions.
4. PostToolUse & Stop record local event_ids including `sol_worker_run`, `astra_worker_run`, `squad_lead_run`,
   `agile_land`, tool errors, codex upstream timeouts, lowercase Stop error, and recasts.
"""

import json
import os
import re
import shlex
import sys
from typing import Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer|squad_lead)"
    r"\s+task=(?P<task>[A-Za-z0-9_.-]+)"
    r"\s+wt=(?P<wt>[^\s\]]+)"
    r"(?:\s+repo=(?P<repo>[^\s\]]+))?\]"
)
SYS_MSG_LOCK_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bcontent="
    r"(\[SUBAGENT_LOCK\s+role=(?:worker|reviewer|squad_lead)\s+task=[A-Za-z0-9_.-]+\s+wt=[^\s\]]+(?:\s+repo=[^\s\]]+)?\])",
    re.S,
)
SUBAGENT_ENVELOPE_RE = re.compile(r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=", re.S)

FORBIDDEN_SHELL_CHARS = set(";&|`><$(){}\n\r\t*?[]")
UUID_SESSION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")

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
TRUSTED_CODEX_BRIDGE = os.path.realpath(os.path.join(PLUGIN_ROOT_REAL, "runtime", "codex-bridge.sh"))
TRUSTED_WORKTREE_SH = os.path.realpath(os.path.join(PLUGIN_ROOT_REAL, "runtime", "worktree.sh"))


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
        entry = (data.get("workspaces") or {}).get(ws_real) or {}
        if isinstance(entry.get("paused"), bool):
            return bool(entry["paused"])
        return entry.get("mode") == "paused"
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


def has_malformed_or_unauthenticated_subagent_marker(text: str) -> bool:
    s = (text or "").lstrip()
    if s.startswith("[SUBAGENT_LOCK") and not LOCK_RE.match(s):
        return True
    if SUBAGENT_ENVELOPE_RE.search(s) and parse_lock_from_entry_text(s) is None:
        return True
    return False


def authenticate_session(payload: dict) -> Tuple[str, Optional[dict], str]:
    """Positive Coordinator Authentication (Astra R2 P0-2 closure).

    Returns:
      ("coordinator", None, "") -> Positively verified user root session
      ("locked", lock_dict, "") -> Locked subagent session (`worker|reviewer|squad_lead`)
      ("untrusted", None, reason) -> Unreadable transcript, malformed lock, or unauthenticated subagent (Fail-Closed!)
    """
    last_in = str(payload.get("lastUserInput") or "")
    direct_lock = parse_lock_from_entry_text(last_in)

    transcript_path = str(payload.get("transcriptPath") or "").strip()
    if transcript_path:
        if not os.path.isfile(transcript_path):
            if direct_lock:
                return "locked", direct_lock, ""
            return "untrusted", None, f"SUBAGENT_GUARD_DENY: Transcript file missing or unreadable ('{transcript_path}'); fail-closed."
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="ignore") as f:
                saw_any_step = False
                saw_root_user = False
                for _ in range(15):
                    line = f.readline()
                    if not line:
                        break
                    try:
                        step = json.loads(line)
                    except json.JSONDecodeError:
                        return "untrusted", None, "SUBAGENT_GUARD_DENY: Corrupted JSONL in session transcript; fail-closed."
                    saw_any_step = True
                    stype = step.get("type")
                    if stype == "PLANNER_RESPONSE":
                        break
                    if stype in ("USER_INPUT", "SYSTEM_MESSAGE"):
                        content = str(step.get("content") or "")
                        parsed = parse_lock_from_entry_text(content)
                        if parsed:
                            return "locked", parsed, ""
                        if stype == "SYSTEM_MESSAGE" and step.get("step_index") == 0:
                            # Subagents start at step_index=0 with SYSTEM_MESSAGE (<SYSTEM_MESSAGE>[Message] sender=...).
                            # If a subagent lacks a valid [SUBAGENT_LOCK] header, NEVER grant coordinator edit privileges!
                            if SUBAGENT_ENVELOPE_RE.search(content) or "[SUBAGENT_LOCK" in content:
                                return (
                                    "untrusted",
                                    None,
                                    "SUBAGENT_GUARD_DENY: Unauthenticated subagent session missing valid [SUBAGENT_LOCK] header.",
                                )
                        if stype == "USER_INPUT":
                            if has_malformed_or_unauthenticated_subagent_marker(content):
                                return "untrusted", None, "SUBAGENT_GUARD_DENY: Malformed [SUBAGENT_LOCK] header in USER_INPUT."
                            saw_root_user = True
                            break
                if saw_root_user:
                    return "coordinator", None, ""
                if direct_lock:
                    return "locked", direct_lock, ""
                if not saw_any_step:
                    return "untrusted", None, "SUBAGENT_GUARD_DENY: Empty session transcript; fail-closed."
                return "untrusted", None, "SUBAGENT_GUARD_DENY: Session lacks positive root USER_INPUT authentication; fail-closed."
        except OSError:
            if direct_lock:
                return "locked", direct_lock, ""
            return "untrusted", None, "SUBAGENT_GUARD_DENY: OS error reading session transcript; fail-closed."

    # No transcriptPath supplied: check lastUserInput strictly
    if direct_lock:
        return "locked", direct_lock, ""
    if has_malformed_or_unauthenticated_subagent_marker(last_in):
        return "untrusted", None, "SUBAGENT_GUARD_DENY: Malformed lock or unauthenticated subagent message."
    return "coordinator", None, ""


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


def _tokenize_safe_command(cmd: str, deny_fn) -> list[str]:
    if any(ch in cmd for ch in FORBIDDEN_SHELL_CHARS):
        deny_fn("SUBAGENT_GUARD_DENY: Shell metacharacters, subshells, or zsh process substitutions are forbidden.")
    try:
        raw_tokens = shlex.split(cmd, posix=False)
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        deny_fn("SUBAGENT_GUARD_DENY: Malformed command string.")
        return []
    if len(raw_tokens) != len(tokens):
        deny_fn("SUBAGENT_GUARD_DENY: Mixed adjacent quoting in command tokens is forbidden.")
    for rtok, tok in zip(raw_tokens, tokens):
        if "~" in rtok or "~" in tok:
            if rtok != tok or not (tok.startswith("~/") and "~" not in tok[2:]):
                deny_fn(f"SUBAGENT_GUARD_DENY: Quoted, escaped, or non-home tilde in token '{rtok}' is forbidden.")
    return tokens


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    ws = primary_workspace(payload)
    conv_id = str(payload.get("conversationId") or "")
    tpath = str(payload.get("transcriptPath") or "")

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

    auth_kind, lock, untrusted_reason = authenticate_session(payload)
    if auth_kind == "untrusted":
        if tool_name in SUBAGENT_COMMUNICATION_TOOLS:
            emit_json_and_exit({"decision": "allow"})
        deny_locked(untrusted_reason)

    if auth_kind == "coordinator":
        decision = "allow" if tool_name in COORDINATOR_AUTO_ALLOW_TOOLS else "ask"
        emit_json_and_exit({"decision": decision})

    assert lock is not None
    role = lock["role"]
    expected_wt = os.path.realpath(os.path.expanduser(lock["wt"]))
    expected_repo = os.path.realpath(os.path.expanduser(lock["repo"])) if lock.get("repo") else ""

    if tool_name in SUBAGENT_COMMUNICATION_TOOLS:
        emit_json_and_exit({"decision": "allow"})

    if tool_name == "manage_task" and role == "squad_lead":
        emit_json_and_exit({"decision": "allow"})

    if tool_name in SUBAGENT_READONLY_TOOLS:
        path_args = iter_path_like_args(args)
        if not path_args:
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Locked {role} subagent must specify an explicit absolute path inside '{expected_wt}'."
            )
        allowed_read_roots = [expected_wt, PLUGIN_ROOT_REAL] + ([expected_repo] if role == "squad_lead" and expected_repo else [])
        for p_arg in path_args:
            if not is_explicit_abs_or_home(p_arg):
                deny_locked(
                    f"SUBAGENT_GUARD_DENY: Relative path '{p_arg}' is forbidden in locked subagent; use absolute '/' or '~/...' path."
                )
            if is_sensitive_path(p_arg) or not any(is_within_dir(p_arg, r) for r in allowed_read_roots):
                deny_locked(
                    f"SUBAGENT_GUARD_DENY: Locked {role} subagent is bound to '{expected_wt}', cannot read '{p_arg}'."
                )
        emit_json_and_exit({"decision": "allow"})

    if tool_name in DIRECT_EDIT_TOOLS:
        if role == "squad_lead":
            path_args = iter_path_like_args(args)
            task_tmp_root = os.path.join(expected_wt, ".task-tmp")
            if len(path_args) == 1 and is_explicit_abs_or_home(path_args[0]):
                target_p = os.path.realpath(os.path.expanduser(path_args[0]))
                # Squad lead may ONLY write dispatch/review files inside <wt>/.task-tmp/ (NEVER business code or step-repo.git!)
                step_git_root = os.path.join(task_tmp_root, "step-repo.git")
                if (
                    not is_sensitive_path(path_args[0])
                    and is_within_dir(target_p, task_tmp_root)
                    and target_p != task_tmp_root
                    and not is_within_dir(target_p, step_git_root)
                ):
                    emit_json_and_exit({"decision": "allow"})
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Squad Lead may only write dispatch files inside '{task_tmp_root}/' (never business source files!)."
            )
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked {role} subagent (task={lock['task']}) is prohibited from invoking '{tool_name}'."
        )

    if tool_name != "run_command":
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked {role} subagent (task={lock['task']}) "
            f"is prohibited from invoking '{tool_name}'."
        )

    cwd_override = args.get("Cwd")
    if cwd_override is not None:
        cwd_str = str(cwd_override).strip()
        if cwd_str and (not is_explicit_abs_or_home(cwd_str) or not is_within_dir(cwd_str, expected_wt)):
            deny_locked(f"SUBAGENT_GUARD_DENY: run_command Cwd must reside inside bound worktree '{expected_wt}'.")

    cmd = str(args.get("CommandLine") or "").strip()
    tokens = _tokenize_safe_command(cmd, deny_locked)

    if len(tokens) < 3 or not is_explicit_abs_or_home(tokens[0]):
        deny_locked("SUBAGENT_GUARD_DENY: Locked subagent must invoke trusted runtime script via absolute or '~/...' path.")
    resolved_exe = os.path.realpath(os.path.expanduser(tokens[0]))

    # Allow squad_lead to invoke trusted worktree.sh on its bound (expected_repo, expected_wt) ONLY!
    if role == "squad_lead" and resolved_exe == TRUSTED_WORKTREE_SH:
        if not expected_repo:
            deny_locked("SUBAGENT_GUARD_DENY: squad_lead lock requires explicit 'repo=<abs_path>' to invoke worktree.sh.")
        wt_sub = tokens[1]
        if wt_sub not in ("import-steps", "recast", "commit-from-host", "land-agile"):
            deny_locked(f"SUBAGENT_GUARD_DENY: squad_lead cannot invoke worktree.sh subcommand '{wt_sub}'.")
        if len(tokens) < 4 or not is_explicit_abs_or_home(tokens[2]) or not is_explicit_abs_or_home(tokens[3]):
            deny_locked("SUBAGENT_GUARD_DENY: worktree.sh repo_dir and wt_dir must be explicit absolute paths.")
        arg_repo = os.path.realpath(os.path.expanduser(tokens[2]))
        arg_wt = os.path.realpath(os.path.expanduser(tokens[3]))
        if arg_repo != expected_repo or arg_wt != expected_wt:
            deny_locked(
                f"SUBAGENT_GUARD_DENY: squad_lead bound to repo='{expected_repo}' wt='{expected_wt}', got repo='{arg_repo}' wt='{arg_wt}'."
            )
        canon_tokens = [TRUSTED_WORKTREE_SH, wt_sub, arg_repo, arg_wt] + tokens[4:]
        emit_json_and_exit({"decision": "allow", "overwrite": {"CommandLine": shlex.join(canon_tokens)}})

    if resolved_exe != TRUSTED_CODEX_BRIDGE or len(tokens) < 4:
        deny_locked(
            f"SUBAGENT_GUARD_DENY: Locked subagent must invoke trusted plugin codex-bridge.sh "
            f"('{TRUSTED_CODEX_BRIDGE}'), got '{resolved_exe}'."
        )

    subcmd = tokens[1]

    if role in ("worker", "squad_lead"):
        if subcmd == "run-worker" and len(tokens) in (5, 6) and tokens[2] in ("sol", "astra"):
            raw_wt, prompt_arg = tokens[3], tokens[4]
            out_arg = tokens[5] if len(tokens) == 6 else ""
        elif subcmd == "resume-worker" and len(tokens) in (6, 7) and tokens[2] in ("sol", "astra"):
            if not UUID_SESSION_RE.match(tokens[3]):
                deny_locked("SUBAGENT_GUARD_DENY: Invalid session_id format for resume-worker (must be canonical UUID).")
            raw_wt, prompt_arg = tokens[4], tokens[5]
            out_arg = tokens[6] if len(tokens) == 7 else ""
        else:
            deny_locked(
                "SUBAGENT_GUARD_DENY: Must call 'codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file>' "
                "or 'codex-bridge.sh resume-worker <sol|astra> <session_id> <wt_dir> <prompt_file>'."
            )
        if not is_explicit_abs_or_home(raw_wt) or not is_explicit_abs_or_home(prompt_arg):
            deny_locked("SUBAGENT_GUARD_DENY: Worker wt_dir and prompt_file must be explicit '/' or '~/...' paths.")
        target_wt = os.path.realpath(os.path.expanduser(raw_wt))
        if target_wt != expected_wt:
            deny_locked(f"SUBAGENT_GUARD_DENY: Subagent bound to '{expected_wt}', cannot target '{target_wt}'.")
        prompt_real = os.path.realpath(os.path.expanduser(prompt_arg))
        if is_sensitive_path(prompt_arg) or not is_within_dir(prompt_real, expected_wt):
            deny_locked(
                f"SUBAGENT_GUARD_DENY: Worker prompt_file must reside inside bound worktree '{expected_wt}'."
            )
        extra_out = []
        if out_arg:
            if not is_explicit_abs_or_home(out_arg) or is_sensitive_path(out_arg) or not is_within_dir(out_arg, expected_wt):
                deny_locked("SUBAGENT_GUARD_DENY: Worker out_file must reside inside bound worktree.")
            extra_out = [os.path.realpath(os.path.expanduser(out_arg))]
        if subcmd == "run-worker":
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "run-worker", tokens[2], target_wt, prompt_real] + extra_out)
        else:
            canon_cmd = shlex.join([TRUSTED_CODEX_BRIDGE, "resume-worker", tokens[2], tokens[3], target_wt, prompt_real] + extra_out)
        emit_json_and_exit({"decision": "allow", "overwrite": {"CommandLine": canon_cmd}})

    if role == "reviewer":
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
    if tool_name == "invoke_subagent" and str(args.get("TypeName") or "") == "bbx-squad-lead":
        act = "squad_lead_run"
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

    # Exit 0 friction anomalies & non-anomaly telemetry counters (fixes be914786 R5 Sol blindspot!):
    if tool_name in DIRECT_EDIT_TOOLS and path_arg.endswith("recast-notes.md"):
        return "worktree", "recast_notes_written", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " recast " in f" {cmd} ":
        return "worktree", "recast_worktree", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " land-agile " in f" {cmd} ":
        return "worktree", "agile_land", 0, False, "NONE"
    if tool_name == "run_command" and "codex-bridge.sh" in cmd and ("run-worker sol" in cmd or "resume-worker sol" in cmd):
        return "codex_bridge", "sol_worker_run", 0, False, "NONE"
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
