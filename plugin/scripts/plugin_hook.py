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
import subprocess as subprocess  # Preserve the pause lookup's subprocess patch point.
import sys
from urllib.parse import unquote, urlparse
from uuid import uuid4

PLUGIN_DIR = Path(__file__).resolve().parents[1]
for source_dir in (PLUGIN_DIR, PLUGIN_DIR / "scripts", PLUGIN_DIR / "runtime"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

from guards.bbx_cli_spec import is_bbx_help_argv, parse_bbx_subcommand_args
from guards.git_fence import HEX40_RE
from guards.policy import (
    BBX_CONFIG_ROOT, BBX_READ_ONLY_SUBCMDS, CODEX_SENSITIVE_PATHS, authenticate_session, host_protected_roots,
    is_workspace_autopilot_fast, is_workspace_paused_fast,
)
from guards.shell_guard import (
    autopilot_command_policy, expand_path, host_command_denial,
    is_trusted_coordinator_bbx_command, locked_bbx_command_denial,
    path_forms, sensitive_path, trusted_bbx_argv,
)
from guards.shell_guard import host_removal as _host_removal

from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
    has_bbx_preflight_event, parse_bbx_json_result, post_tool_diagnostic, post_tool_exit, project_merge_telemetry,
    transcript_user_entries, user_intent_evidence, user_message_text,
)
from bbx_schema import _atomic_write_json, _repo_common_git

QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)
AUTOPILOT_PROMPT = (
    "[BBX Autopilot ON] 当前用户点击 Proceed 或明确下达开工指令后，才启用执行自动放行；"
    "merge-main 仍须人工确认。"
    "放行后，对带明确推荐倾向的常规中间决策，请直接在正文说明所选推荐方案并继续推进；"
    "无推荐倾向的跨盒复用抉择正常调用 ask_question 交用户拍板。"
)
AUTOPILOT_OFF_PROMPT = (
    "[BBX Autopilot OFF] 全自动推荐模式已关闭；中间决策请正常调用 ask_question 交用户拍板。"
)
PRE_INVOCATION_STATE_LIMIT = 64
PRE_INVOCATION_PAUSED = "paused_after_on"
INTENT_SOURCE_SCHEMA = "bbx.intent_source.v1"
INTENT_EVIDENCE_LIMIT = 256 * 1024
INTENT_INSTANCE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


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


def _read_pre_invocation_state(path: str) -> dict[str, bool | str]:
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                state = json.load(stream)
            if isinstance(state, dict) and all(
                isinstance(value, bool) or value == PRE_INVOCATION_PAUSED for value in state.values()
            ):
                return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _record_pre_invocation_state(session_key: str, autopilot: bool, *, paused: bool) -> bool | str:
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
            current = PRE_INVOCATION_PAUSED if paused and previous else autopilot
            if (previous == current and len(state) <= PRE_INVOCATION_STATE_LIMIT
                    and next(reversed(state), None) == session_key):
                return previous
            state.pop(session_key, None)
            state[session_key] = current
            if len(state) > PRE_INVOCATION_STATE_LIMIT:
                state = dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:])
            _atomic_write_json(path, state)
    except (OSError, ValueError):
        pass
    return previous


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


def _intent_from_invocation(payload: dict, cwd: str, *, latest_only: bool = False) -> dict:
    confirmation = payload.get("userConfirmation")
    if confirmation is False or (isinstance(confirmation, dict) and confirmation.get("approved") is False):
        return {}
    text = user_message_text(payload.get("lastUserInput"))
    source = _intent_from_user_fields(payload, text, cwd, ref="user_input")
    if source or (latest_only and text.strip()):
        return source
    transcript = payload.get("transcriptPath")
    if not isinstance(transcript, str) or not 0 < len(transcript) <= 4096:
        return {}
    path = _safe_evidence_path(transcript, cwd)
    with _open_regular(path) as stream:
        offset = max(0, stream.seek(0, os.SEEK_END) - INTENT_EVIDENCE_LIMIT)
        stream.seek(offset)
        tail = stream.read(INTENT_EVIDENCE_LIMIT)
    for row, position in transcript_user_entries(tail, offset):
        source = _intent_from_user_fields(row, user_message_text(row), cwd, ref=f"{path}#{position}")
        if source or latest_only:
            return source
    return {}


@contextmanager
def _intent_state():
    override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    config = Path(override or BBX_CONFIG_ROOT).expanduser().resolve()
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config / "intent_source_state.json"
    with _open_regular(config / ".intent_source_state.lock", os.O_CREAT | os.O_RDWR) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            state = json.loads(_read_local_bytes(path, 2**21))
        except (FileNotFoundError, ValueError, RecursionError):
            state = {}
        yield path, state if isinstance(state, dict) else {}


def _save_intent_state(path: Path, state: dict, key: str, value: dict) -> None:
    state.pop(key, None)
    state[key] = value
    _atomic_write_json(str(path), dict(list(state.items())[-PRE_INVOCATION_STATE_LIMIT:]))


def _capture_intent_source(payload: dict, cwd: str) -> None:
    try:
        key = _intent_session_key(payload)
        if not key or not (source := _intent_from_invocation(payload, cwd)):
            return
        with _intent_state() as (path, state):
            current = state.get(key)
            if isinstance(current, dict) and current.get("digest") == source["digest"]:
                source = current
                if next(reversed(state), None) == key:
                    return
            _save_intent_state(path, state, key, source)
    except Exception:
        # Evidence collection is optional and must never affect the hook decision.
        pass


def handle_pre_invocation(payload: dict) -> None:
    if authenticate_session(payload)[0] != "coordinator":
        emit_json_and_exit({})

    workspace = primary_workspace(payload)
    session_key = (str(payload.get("conversationId") or "").strip()
                   or str(payload.get("transcriptPath") or "").strip())
    paused = is_workspace_paused_fast(workspace)
    autopilot = not paused and is_workspace_autopilot_fast(workspace)
    previous = _record_pre_invocation_state(session_key, autopilot, paused=paused) if session_key else False
    if not paused:
        _capture_intent_source(payload, str(payload.get("cwd") or workspace or os.getcwd()))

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


def _has_execution_approval(payload: dict, cwd: str) -> bool:
    confirmation = payload.get("userConfirmation")
    if confirmation is True or (isinstance(confirmation, dict) and confirmation.get("approved") is True):
        return True
    try:
        return bool(_intent_from_invocation(payload, cwd, latest_only=True))
    except (OSError, ValueError, RecursionError):
        return False


def _planning_bbx_command(command: str, cwd: str) -> bool:
    argv = trusted_bbx_argv(command, cwd)
    if is_bbx_help_argv(argv):
        return True
    if len(argv) < 2:
        return False
    subcommand = argv[1]
    options, _ = parse_bbx_subcommand_args(subcommand, argv[2:])
    if options is None:
        return False
    if subcommand == "review":
        return options.get("--mode") == "plan-audit"
    if subcommand == "autopilot":
        return options.get("--state") == "status"
    return subcommand in BBX_READ_ONLY_SUBCMDS and not {"--apply", "--refresh", "--out"} & options.keys()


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

    execution_tool = tool_name in DIRECT_EDIT_TOOLS or tool_name in {"invoke_subagent", "swarm"}
    execution_approved = (autopilot and (execution_tool or tool_name in {"run_command", "ask_question"})
                          and _has_execution_approval(payload, base_cwd))
    if autopilot and tool_name == "run_command":
        allow = not confirm and (execution_approved or _planning_bbx_command(command, raw_cwd))
        emit_json_and_exit({"decision": "allow" if allow else "ask"})
    if autopilot and execution_tool and not execution_approved:
        emit_json_and_exit({"decision": "ask"})
    if execution_approved and tool_name == "ask_question":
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
        if source is None and has_identity:
            source = _intent_from_invocation(payload, cwd)
        if not isinstance(source, dict) or not all(isinstance(source.get(field), str) for field in (
            "kind", "ref", "digest", "excerpt",
        )):
            return
        evidence = {field: source[field] for field in ("kind", "ref", "digest", "excerpt")}
        if (evidence["kind"] != "user_confirmed" or len(evidence["excerpt"]) > 1200
                or not re.fullmatch(r"[0-9a-f]{64}", evidence["digest"])):
            return
        if _write_intent_source(repo, target, reported_id, evidence):
            _save_intent_state(path, state, key, {"digest": evidence["digest"]})


def _merge_telemetry(result: dict, repo: Path, target: str, verified: str) -> dict:
    metrics = project_merge_telemetry(result)
    metrics.update(project_merge_telemetry(result.get("merge_telemetry")))
    record_path = result.get("merge_record")
    if len(metrics) < 6 and isinstance(record_path, str) and HEX40_RE.fullmatch(verified):
        try:
            with _metadata_dir(repo, "merges") as (directory, fd):
                name = f"{verified}.json"
                if Path(record_path) != directory / name:
                    return metrics
                record = json.loads(_read_local_bytes(name, 2**20, dir_fd=fd))
            if isinstance(record, dict) and record.get("target_ref") == target and record.get("verified_sha") == verified:
                fallback = project_merge_telemetry(record)
                fallback.update(project_merge_telemetry(record.get("merge_telemetry")))
                return {**fallback, **metrics}
        except (OSError, ValueError, RecursionError):
            pass
    return metrics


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
    repo = (Path(cwd) / Path(operands[0]).expanduser()).resolve()
    if subcommand == "merge-main":
        if result.get("target_ref", target) == target:
            return _merge_telemetry(result, repo, target, operands[2])
        return {}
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
    if (tool_name == "run_command" and act in ("child_create", "batch_init", "child_merge") and rc == 0
            and not err_str and (reported_exit is None or type(reported_exit) is int)):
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
