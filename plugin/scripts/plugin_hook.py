#!/usr/bin/env python3
"""Host lifecycle telemetry and explicit PreToolUse denials."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.parse import unquote, urlparse
from uuid import uuid4

PLUGIN_DIR = Path(__file__).resolve().parents[1]
for source_dir in (PLUGIN_DIR, PLUGIN_DIR / "scripts", PLUGIN_DIR / "runtime"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

from guards.bbx_cli_spec import parse_bbx_subcommand_args
from guards.policy import (
    CODEX_SENSITIVE_PATHS, authenticate_session, host_protected_roots,
    is_workspace_autopilot_fast, is_workspace_paused_fast, workspace_config_dir,
)
from guards.shell_guard import (
    autopilot_command_policy, expand_path, host_command_denial,
    is_trusted_coordinator_bbx_command, locked_bbx_command_denial,
    path_forms, sensitive_path, trusted_bbx_argv, within,
)

from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
    has_bbx_preflight_event, parse_bbx_json_result, post_tool_diagnostic, post_tool_exit, project_merge_telemetry,
    transcript_user_entries, user_intent_evidence, user_message_text,
)
from bbx_hygiene_cursor import check_simplification_due, record_reminded, state_path
from bbx_ledger import _file_lock, _metadata_directory, matches_locked_slice
from bbx_schema import _atomic_write_json, _repo_common_git

QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)
AUTOPILOT_PROMPT = (
    "[BBX Autopilot ON] 保留计划 Proceed 首锚点与 merge-main 尾锚点；"
    "仅在进入 BBX 执行过程（Proceed 或显式进入 BBX 编队）后至 merge-main 前，"
    "自动采纳带唯一 (Recommended) 的常规中间决策；规划态与无推荐倾向的抉择一律交用户拍板。"
)
AUTOPILOT_OFF_PROMPT = (
    "[BBX Autopilot OFF] 全自动推荐模式已关闭；中间决策请正常调用 ask_question 交用户拍板。"
)
PRE_INVOCATION_STATE_LIMIT = 64
PRE_INVOCATION_PAUSED = "paused_after_on"
PLANNING_PROMPT_RE = re.compile(r"(?:^|\s)/(?:plan|grill-me|bbx-plan-max)(?=\s|$)", re.I)
INTENT_WITHDRAWAL_RE = re.compile(
    r"^(?:(?:i )?(?:reject(?:ed)?|decline)\b|hold off\b|(?:no,\s*)?(?:do not|don't) (?:proceed|start|execute|implement)\b|"
    r"(?:proceed with|continue) (?:the )?planning\b|撤回(?:批准|确认)|不批准|(?:先)?(?:不要|别)(?:开工|执行|实施))",
    re.I,
)
BBX_EXEC_UNLOCK_SUBCMDS = frozenset({"child-create", "batch-init", "run", "reverify", "stage", "recast", "land-batch"})
INTENT_SOURCE_SCHEMA = "bbx.intent_source.v1"
INTENT_EVIDENCE_LIMIT = 256 * 1024
INTENT_INSTANCE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


COORDINATOR_AUTO_ALLOW_TOOLS = SUBAGENT_READONLY_TOOLS | DIRECT_EDIT_TOOLS | {
    "invoke_subagent", "define_subagent", "manage_subagents", "send_message", "manage_task",
    "ask_question", "search_web", "search_marketplace", "list_plugin_accounts",
    "schedule", "run_workflow", "swarm",
}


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


def _session_key(payload: dict) -> str:
    return (str(payload.get("conversationId") or "").strip()
            or str(payload.get("transcriptPath") or "").strip())


def _pre_invocation_paths() -> tuple[str, str, str]:
    config_dir = workspace_config_dir()
    return (
        config_dir,
        os.path.join(config_dir, "pre_invocation_state.json"),
        os.path.join(config_dir, ".pre_invocation_state.lock"),
    )


def _parse_session_entry(value: object) -> tuple[bool | str, bool | None, bool] | None:
    if isinstance(value, bool) or value == PRE_INVOCATION_PAUSED:
        return value, None, False
    if isinstance(value, dict):
        prompt = value.get("prompt", False)
        exec_unlocked = value.get("exec_unlocked")
        merge_locked = value.get("merge_locked", False)
        if ((isinstance(prompt, bool) or prompt == PRE_INVOCATION_PAUSED)
                and (exec_unlocked is None or isinstance(exec_unlocked, bool))
                and isinstance(merge_locked, bool)):
            return prompt, exec_unlocked, merge_locked
    return None


def _encode_session_entry(
    prompt: bool | str, exec_unlocked: bool | None, *, merge_locked: bool = False,
) -> bool | str | dict:
    if exec_unlocked is None and not merge_locked:
        return prompt
    entry: dict[str, bool | str | None] = {"prompt": prompt, "exec_unlocked": exec_unlocked}
    if merge_locked:
        entry["merge_locked"] = True
    return entry


def _read_pre_invocation_state(path: str) -> dict[str, bool | str | dict]:
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                state = json.load(stream)
            if isinstance(state, dict) and all(_parse_session_entry(value) is not None for value in state.values()):
                return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _record_pre_invocation_state(
    session_key: str, autopilot: bool, *, paused: bool, exec_signal: bool | None = None,
) -> bool | str:
    previous: bool | str = False
    try:
        config_dir, path, lock_path = _pre_invocation_paths()
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        # Keep the lock on a separate inode because the cache is replaced on write.
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read_pre_invocation_state(path)
            parsed = _parse_session_entry(state[session_key]) if session_key in state else (False, None, False)
            previous, prev_exec, _ = parsed if parsed is not None else (False, None, False)
            current_prompt = PRE_INVOCATION_PAUSED if paused and previous else autopilot
            current_exec = prev_exec if exec_signal is None else exec_signal
            entry = _encode_session_entry(current_prompt, current_exec, merge_locked=False)
            if (session_key in state and state[session_key] == entry
                    and len(state) <= PRE_INVOCATION_STATE_LIMIT
                    and next(reversed(state), None) == session_key):
                return previous
            state.pop(session_key, None)
            state[session_key] = entry
            if len(state) > PRE_INVOCATION_STATE_LIMIT:
                state = dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:])
            _atomic_write_json(path, state)
    except (OSError, ValueError):
        pass
    return previous


def _read_session_exec_state(session_key: str) -> tuple[bool | None, bool]:
    if not session_key:
        return None, False
    try:
        _, path, _ = _pre_invocation_paths()
        state = _read_pre_invocation_state(path)
        if session_key not in state:
            return None, False
        parsed = _parse_session_entry(state[session_key])
        return (parsed[1], parsed[2]) if parsed is not None else (None, False)
    except (OSError, ValueError):
        return None, False


def _set_session_exec_unlocked(session_key: str, unlocked: bool, *, merge_locked: bool = False) -> None:
    if not session_key:
        return
    try:
        config_dir, path, lock_path = _pre_invocation_paths()
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read_pre_invocation_state(path)
            parsed = _parse_session_entry(state[session_key]) if session_key in state else (False, None, False)
            prompt, prev_exec, prev_merge_locked = parsed if parsed is not None else (False, None, False)
            entry = _encode_session_entry(prompt, unlocked, merge_locked=merge_locked)
            if (prev_exec is unlocked and prev_merge_locked is merge_locked
                    and session_key in state and state[session_key] == entry
                    and len(state) <= PRE_INVOCATION_STATE_LIMIT
                    and next(reversed(state), None) == session_key):
                return
            state.pop(session_key, None)
            state[session_key] = entry
            if len(state) > PRE_INVOCATION_STATE_LIMIT:
                state = dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:])
            _atomic_write_json(path, state)
    except (OSError, ValueError):
        pass


@contextmanager
def _open_regular(path, flags=os.O_RDONLY, *, dir_fd=None):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Expected a regular file")
        yield stream


def _read_local_bytes(path, limit, *, dir_fd=None) -> bytes:
    with _open_regular(path, dir_fd=dir_fd) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Local evidence exceeds the read limit")
    return raw


def _intent_session_key(payload: dict) -> str:
    for field in ("conversationId", "transcriptPath"):
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            return hashlib.sha256(f"{field}\0{value.strip()}".encode()).hexdigest()
    return ""


def _safe_evidence_path(value: str, cwd: str) -> str:
    roots = {form for root in host_protected_roots(True) for form in path_forms(expand_path(root), cwd)}
    path = os.path.join(cwd, os.path.expanduser(value))
    if sensitive_path(path, cwd, roots):
        raise OSError("Protected evidence path")
    return os.path.abspath(path)


ARTIFACT_APPROVAL_URI = re.compile(r"^Comments on artifact URI:\s*(file://\S+)", re.M)
ARTIFACT_APPROVED_LINE = re.compile(r"^The user has approved this document\.\s*$", re.M)


def _approved_artifact_path_from_text(text: str) -> str:
    if not text or not ARTIFACT_APPROVED_LINE.search(text):
        return ""
    match = ARTIFACT_APPROVAL_URI.search(text)
    if not match:
        return ""
    parsed = urlparse(match.group(1))
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return ""
    return unquote(parsed.path)


def _intent_from_user_fields(fields: dict, text: str, cwd: str, *, ref: str) -> dict:
    confirmation = fields.get("userConfirmation")
    details = confirmation if isinstance(confirmation, dict) else {}
    if confirmation is False or details.get("approved", True) is not True:
        return {}
    path = fields.get("approvalArtifactPath") or details.get("artifactPath") or _approved_artifact_path_from_text(text)
    if isinstance(path, str) and 0 < len(path) <= 4096:
        try:
            path = _safe_evidence_path(path, cwd)
            if source := user_intent_evidence(_read_local_bytes(path, INTENT_EVIDENCE_LIMIT), path, confirmed=True):
                return source
        except (OSError, ValueError):
            pass
    explicit = user_message_text(fields.get("userConfirmationMessage")) or user_message_text(confirmation)
    confirmed = bool(explicit) or confirmation is True or details.get("approved") is True
    return user_intent_evidence((explicit or text).encode(), ref, confirmed=confirmed)


def _withdraws_intent(fields: dict, text: str) -> bool:
    confirmation = fields.get("userConfirmation")
    return (confirmation is False or fields.get("approved") is False
            or (isinstance(confirmation, dict) and confirmation.get("approved") is False)
            or bool(PLANNING_PROMPT_RE.search(text) or INTENT_WITHDRAWAL_RE.match(text.lstrip())))


def _transcript_user_turns(payload: dict, cwd: str):
    transcript = payload.get("transcriptPath")
    if not isinstance(transcript, str) or not 0 < len(transcript) <= 4096:
        return
    path = _safe_evidence_path(transcript, cwd)
    with _open_regular(path) as stream:
        offset = max(0, stream.seek(0, os.SEEK_END) - INTENT_EVIDENCE_LIMIT)
        stream.seek(offset)
        tail = stream.read(INTENT_EVIDENCE_LIMIT)
    for row, position in transcript_user_entries(tail, offset):
        yield row, f"{path}#{position}"


def _intent_from_invocation(payload: dict, cwd: str, *, search_history: bool) -> tuple[dict | None, bool]:
    """Return observed evidence or withdrawal and whether it came from the invocation itself."""
    text = user_message_text(payload.get("lastUserInput"))
    withdrawn = _withdraws_intent(payload, text)
    direct = {"withdrawn": True} if withdrawn else _intent_from_user_fields(payload, text, cwd, ref="user_input")
    try:
        for row, turn in _transcript_user_turns(payload, cwd):
            row_text = user_message_text(row)
            if direct:
                # The newest transcript turn can identify a direct approval even when its evidence is a file.
                if (withdrawn or (text.strip() and text.strip() == row_text.strip())
                        or direct.get("digest") == hashlib.sha256(row_text.encode()).hexdigest()):
                    return {**direct, "turn": turn}, True
                break
            if _withdraws_intent(row, row_text):
                return {"withdrawn": True, "turn": turn}, False
            if source := _intent_from_user_fields(row, row_text, cwd, ref=turn):
                return {**source, "turn": turn}, False
            if not search_history:
                break
    except (OSError, ValueError, RecursionError):
        pass
    return ({**direct, "turn": ""}, True) if direct else (None, False)


def _transcript_turn_delta(turn: str, previous: str) -> int | None:
    path, _, position = turn.rpartition("#")
    previous_path, _, previous_position = previous.rpartition("#")
    if path == previous_path and position.isdecimal() and previous_position.isdecimal():
        return int(position) - int(previous_position)
    return None


def _refresh_intent(current: dict | None, observed: dict, direct: bool) -> dict:
    if current is None:
        return observed
    previous = current.get("turn")
    previous = previous if isinstance(previous, str) else ""
    turn = observed["turn"]
    delta = _transcript_turn_delta(turn, previous)
    if delta is not None and delta < 0:
        if observed.get("withdrawn") and direct:
            return {**observed, "turn": previous}
        return current
    if observed.get("withdrawn"):
        return {**observed, "turn": turn or previous}
    if current.get("withdrawn") or ("kind" not in current and "turn" not in current):
        if (direct and delta is None) or (delta is not None and delta > 0):
            return observed
        # A digest-only record or a withdrawal without a position cannot corroborate a transcript replay.
        return current if previous else {"withdrawn": True, "turn": turn}
    if current.get("digest") == observed["digest"] and (not turn or not previous or turn == previous):
        return {**current, "turn": previous or turn}
    return observed


@contextmanager
def _intent_state():
    config = Path(workspace_config_dir())
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config / "intent_source_state.json"
    with _open_regular(config / ".intent_source_state.lock", os.O_CREAT | os.O_RDWR) as lock:
        deadline = time.monotonic() + 0.5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
        try:
            state = json.loads(_read_local_bytes(path, 2**21))
        except (FileNotFoundError, ValueError, RecursionError):
            state = {}
        yield path, state if isinstance(state, dict) else {}


def _save_intent_state(path: Path, state: dict, key: str, value: dict) -> None:
    state.pop(key, None)
    state[key] = value
    _atomic_write_json(str(path), dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:]))


def _capture_intent_source(payload: dict, cwd: str, *, paused: bool = False) -> None:
    try:
        key = _intent_session_key(payload)
        if not key:
            return
        observed, direct = _intent_from_invocation(payload, cwd, search_history=True)
        if observed is None or (paused and not observed.get("withdrawn")):
            return
        with _intent_state() as (path, state):
            current = state.get(key)
            current = current if isinstance(current, dict) else None
            source = _refresh_intent(current, observed, direct)
            if source != current or next(reversed(state), None) != key:
                _save_intent_state(path, state, key, source)
    except Exception:
        # Evidence collection is optional and must never affect the hook decision.
        pass


def _simplification_reminder(workspace: str) -> str | None:
    try:
        directory = state_path(workspace).parent
        _metadata_directory(directory, create=True)
        # Serialize the check and record across hook processes. Cursor writes take their own lock.
        with _file_lock(directory / ".hygiene-reminder.lock"):
            status = check_simplification_due(workspace)
            if status["due"] and status["main_sha"] != status["last_reminded_main_sha"]:
                message = " ".join(status["reminder"].splitlines())
                record_reminded(workspace, status["main_sha"])
                return message
    except Exception:
        pass
    return None


def handle_pre_invocation(payload: dict) -> None:
    if authenticate_session(payload)[0] != "coordinator":
        emit_json_and_exit({})

    workspace = primary_workspace(payload)
    session_key = _session_key(payload)
    paused = is_workspace_paused_fast(workspace)
    autopilot = not paused and is_workspace_autopilot_fast(workspace)
    cwd = str(payload.get("cwd") or workspace or os.getcwd())
    exec_signal = None if paused else _turn_exec_signal(payload, cwd, allow_transcript=True)
    previous = (
        _record_pre_invocation_state(session_key, autopilot, paused=paused, exec_signal=exec_signal)
        if session_key else False
    )
    _capture_intent_source(payload, cwd, paused=paused)

    messages = []
    if not paused:
        if autopilot != previous:
            messages.append(AUTOPILOT_PROMPT if autopilot else AUTOPILOT_OFF_PROMPT)
        executing = exec_signal if exec_signal is not None else _read_session_exec_state(session_key)[0]
        if executing and workspace and (reminder := _simplification_reminder(workspace)):
            messages.append(reminder)
    steps = [{"systemMessage": {"systemMessage": message}} for message in messages]
    emit_json_and_exit({"injectSteps": steps} if steps else {})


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


def _turn_exec_signal(payload: dict, cwd: str, *, allow_transcript: bool) -> bool | None:
    confirmation = payload.get("userConfirmation")
    text = user_message_text(payload.get("lastUserInput"))
    if _withdraws_intent(payload, text):
        return False
    if confirmation is True or (isinstance(confirmation, dict) and confirmation.get("approved") is True):
        return True
    try:
        if _intent_from_user_fields(payload, text, cwd, ref="user_input"):
            return True
    except (OSError, ValueError, RecursionError):
        return False
    if text.strip():
        return None
    if not allow_transcript:
        return None
    try:
        for row, ref in _transcript_user_turns(payload, cwd):
            entry_text = user_message_text(row)
            if _withdraws_intent(row, entry_text):
                return False
            if _intent_from_user_fields(row, entry_text, cwd, ref=ref):
                return True
            break
    except (OSError, ValueError, RecursionError):
        return None
    return None


def _is_autopilot_execution_unlocked(payload: dict, cwd: str) -> bool:
    session_key = _session_key(payload)
    persisted, merge_locked = _read_session_exec_state(session_key) if session_key else (None, False)
    if merge_locked:
        return False
    signal = _turn_exec_signal(payload, cwd, allow_transcript=(persisted is None))
    if signal is not None:
        return signal
    return bool(persisted)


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
    elif non_root and tool_name in DIRECT_EDIT_TOOLS and isinstance(lock, dict) and lock.get("wt"):
        wt_roots = path_forms(expand_path(str(lock["wt"])), base_cwd)
        if any(
            not any(within(form, root) for root in wt_roots)
            for path in paths or [raw_cwd] for form in path_forms(path, raw_cwd)
        ):
            reason = "Tool edit target is outside the locked worktree."
    elif tool_name == "run_command":
        if non_root:
            reason = locked_bbx_command_denial(command, raw_cwd, lock, slice_matcher=matches_locked_slice)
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
        if _is_autopilot_execution_unlocked(payload, base_cwd):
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


@contextmanager
def _metadata_dir(repo: Path, directory: str, *, create: bool = False):
    if (repo / ".git").is_symlink() or not (common := _repo_common_git(str(repo))):
        raise OSError("No local Git directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        fd = os.open(common, flags)
        opened.callback(os.close, fd)
        for part in ("bbx", directory):
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            fd = os.open(part, flags, dir_fd=fd)
            opened.callback(os.close, fd)
        yield Path(common) / "bbx" / directory, fd


def _read_instance(fd: int, key: str, target: str) -> str:
    raw = _read_local_bytes(key, 4096, dir_fd=fd).decode().strip()
    if INTENT_INSTANCE_ID.fullmatch(raw):
        return raw
    marker = json.loads(raw)
    if isinstance(marker, dict) and marker.get("target_ref", target) == target:
        marker = marker.get("instance_id")
    if not isinstance(marker, str) or not INTENT_INSTANCE_ID.fullmatch(marker):
        raise ValueError("Invalid branch instance marker")
    return marker


def _replace_sidecar(fd: int, name: str, record: dict) -> None:
    # Keep the temporary file and the final rename inside the opened directory.
    data = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode()
    temp = f".{name}.{uuid4().hex}.tmp"
    temp_fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(temp_fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def _write_intent_source(repo: Path, target: str, reported_id: object, source: dict) -> bool:
    if reported_id is not None and (not isinstance(reported_id, str) or not INTENT_INSTANCE_ID.fullmatch(reported_id)):
        return False
    key = hashlib.sha256(target.encode()).hexdigest()[:16]
    name = f"{key}.intent.json"
    with _metadata_dir(repo, "instances", create=reported_id is not None) as (_, fd):
        try:
            recorded_id = _read_instance(fd, key, target)
        except FileNotFoundError:
            recorded_id = None
        if reported_id and recorded_id and reported_id != recorded_id:
            return False
        instance_id = reported_id or recorded_id
        if not instance_id:
            return False
        try:
            existing = json.loads(_read_local_bytes(name, 2**20, dir_fd=fd))
        except FileNotFoundError:
            existing = None
        revisions = []
        if existing is not None:
            if (not isinstance(existing, dict) or existing.get("schema") != INTENT_SOURCE_SCHEMA
                    or existing.get("target_ref") != target or not isinstance(existing.get("revisions"), list)):
                return False
            if existing.get("instance_id") == instance_id:
                if all(existing.get(field) == value for field, value in source.items()):
                    return True
                previous = {field: existing.get(field) for field in (*source, "updated_at")}
                revisions = [*existing["revisions"], previous]
            elif not recorded_id:
                return False  # Only the current marker can corroborate an instance change.
        record = {"schema": INTENT_SOURCE_SCHEMA, "target_ref": target, "instance_id": instance_id, **source,
                  "updated_at": datetime.now(timezone.utc).isoformat(), "revisions": revisions}
        _replace_sidecar(fd, name, record)
        return True


def _bind_pending_intent(payload: dict, repo: Path, target: str, reported_id: object, cwd: str) -> None:
    if not (key := _intent_session_key(payload)):
        return
    has_identity = bool(payload.get("lastUserInput") or payload.get("transcriptPath"))
    if has_identity and authenticate_session(payload)[0] != "coordinator":
        return
    with _intent_state() as (path, state):
        source = state.get(key)
        source = source if isinstance(source, dict) else None
        if has_identity or _withdraws_intent(payload, ""):
            observed, direct = _intent_from_invocation(payload, cwd, search_history=source is None)
            if observed is not None and observed.get("withdrawn"):
                withdrawal = _refresh_intent(source, observed, direct)
                if withdrawal != source:
                    _save_intent_state(path, state, key, withdrawal)
                if withdrawal.get("withdrawn"):
                    return
            elif source is None:
                source = observed
        if not isinstance(source, dict) or not all(isinstance(source.get(field), str) for field in (
            "kind", "ref", "digest", "excerpt",
        )):
            return
        evidence = {field: source[field] for field in ("kind", "ref", "digest", "excerpt")}
        if (evidence["kind"] != "user_confirmed" or len(evidence["excerpt"]) > 1200
                or not re.fullmatch(r"[0-9a-f]{64}", evidence["digest"])):
            return
        if _write_intent_source(repo, target, reported_id, evidence):
            _save_intent_state(path, state, key, {"digest": evidence["digest"], "turn": source.get("turn", "")})


def _merge_telemetry(result: dict) -> dict:
    return project_merge_telemetry(result.get("merge_telemetry"))


def _observe_bbx_result(payload: dict, command: str, cwd: str, response: object) -> dict:
    argv = trusted_bbx_argv(command, cwd)
    if len(argv) < 2 or argv[1] not in ("child-create", "batch-init", "merge-main"):
        return {}
    subcommand = argv[1]
    options, operands = parse_bbx_subcommand_args(subcommand, argv[2:])
    if options is None or len(operands) != {"child-create": 2, "batch-init": 1, "merge-main": 3}[subcommand]:
        return {}
    if not (result := parse_bbx_json_result(response)):
        return {}
    branch = options.get("--branch", "") if subcommand == "batch-init" else operands[1]
    target = "refs/heads/" + branch.removeprefix("refs/heads/")
    if not target.startswith("refs/heads/feat/") or target == "refs/heads/feat/":
        return {}
    if subcommand == "batch-init" and ("--goal" not in options or
            ("--slices" in options) == ("--slices-file" in options)):
        return {}
    if subcommand == "merge-main":
        if result.get("target_ref", target) == target:
            return _merge_telemetry(result)
        return {}
    repo = (Path(cwd) / Path(operands[0]).expanduser()).resolve()
    run = result.get("run")
    run = run if subcommand == "batch-init" and isinstance(run, dict) else {}
    if result.get("target_ref", run.get("target_ref")) != target or run.get("target_ref", target) != target:
        return {}
    if "repo" in result:
        if not isinstance(result["repo"], str):
            return {}
        reported_repo = (Path(cwd) / Path(result["repo"]).expanduser()).resolve()
        if reported_repo != repo:
            common = _repo_common_git(str(repo))
            if not common or _repo_common_git(str(reported_repo)) != common:
                return {}
    reported_id = result.get("instance_id", run.get("instance_id"))
    if run.get("instance_id", reported_id) != reported_id:
        return {}
    _bind_pending_intent(payload, repo, target, reported_id, cwd)
    return {}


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
    command = str(lower_args.get("commandline") or "")
    if comp == "codex_bridge" and rc == 1 and has_bbx_preflight_event(response):
        if trusted_bbx_argv(command, raw_cwd)[1:2] in (["run"], ["review"], ["probe"]):
            emit_json_and_exit({})
    merge_telemetry = None
    if (tool_name == "run_command" and rc == 0 and not err_str
            and (reported_exit is None or type(reported_exit) is int)):
        argv = trusted_bbx_argv(command, raw_cwd)
        subcmd = argv[1] if len(argv) >= 2 else ""
        if session_key := _session_key(payload):
            if subcmd in BBX_EXEC_UNLOCK_SUBCMDS:
                _set_session_exec_unlocked(session_key, True, merge_locked=False)
            elif subcmd == "merge-main":
                _set_session_exec_unlocked(session_key, False, merge_locked=True)
        if act in ("child_create", "batch_init", "child_merge"):
            try:
                merge_telemetry = _observe_bbx_result(payload, command, raw_cwd, response) or None
            except Exception:
                pass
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
        merge_telemetry=merge_telemetry,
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
