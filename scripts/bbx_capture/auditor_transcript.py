"""Extract attributable orchestration facts from Antigravity JSONL transcripts."""

import json
import posixpath
import re

from .auditor_commands import (
    COMMAND_TOOLS, EDIT_TOOLS, READ_TOOLS, SHA_RE, command_parts, command_text,
    full_oid, installed_plugin, paths_from, scratch_path, shell_commands,
)
from .auditor_transcript_commands import bbx_command, completed, operations as command_operations
from .runtime_contract import policy
from .auditor_input import Frame, jsonl, obj, pick, reference, sequence, timestamp

_APPROVE = re.compile(
    r"^(?:我(?:已)?|可以[，, ]*)?(?:(?:重新|再次)?(?:确认|同意|批准|授权)|可以合并|可以快进|合入|合并)"
    r"|^(?:i\s+)?(?:(?:re-?)?approve\b|approved\b|yes\b|go ahead\b|merge\b)", re.I,
)
_QUESTION = re.compile(r"吗|[？?]")
_CONDITIONAL = re.compile(r"如果|条件|除非|\b(?:if|unless|pending)\b", re.I)
_REJECT = re.compile(r"不(?:同意|批准|合并|确认|要)|取消|暂缓|撤回|撤销|暂停|\b(?:not|don't|reject|cancel|withdraw|revoke)\b", re.I)
_WITHDRAW = re.compile(
    r"^(?:(?:我(?:现在)?|请|先|确认)\s*)*(?:取消|暂缓|暂停|停止|不要|别|不(?:再)?同意|撤回|撤销)"
    r"(?:此次|这次|本次)?(?:合并|合入|快进|授权|批准|确认)"
    r"|^(?:please\s+|i\s+)*(?:(?:cancel|stop|don't|do not|hold off on)\s+(?:(?:the|this)\s+)?merg(?:e|ing)\b"
    r"|(?:withdraw|revoke)\s+(?:my\s+)?(?:merge\s+)?(?:approval|authorization)\b)", re.I,
)
_EXIT = re.compile(r"\b(?:exit(?:ed with)?(?:[ _-]+(?:status|code))?|returncode)\s*(?::|=|\s)\s*(-?\d+)\b", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(map(text_of, value))
    if isinstance(value, dict):
        return "\n".join(text_of(value[key]) for key in ("text", "content", "output", "stdout", "stderr", "message")
                         if key in value)
    return ""


def _approval_target(text, pending):
    refs = set(SHA_RE.findall(text.lower()))
    if not refs:
        return pending
    return full_oid(refs.pop()) if len(refs) == 1 else None


def _decode_arg(key, value):
    if isinstance(value, str) and len(value) >= 2:
        if value[0] == '"' and value[-1] == '"':
            try:
                decoded = json.loads(value)
                return decoded if isinstance(decoded, str) else value
            except ValueError:
                return value
        if value[0] == "[" and value[-1] == "]" and key.lower().replace("_", "") in {"paths", "filepaths", "searchpaths", "files"}:
            try:
                decoded = json.loads(value)
                return decoded if isinstance(decoded, list) else value
            except ValueError:
                return value
    return value


def args_of(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return {key: _decode_arg(key, item) for key, item in obj(value).items()}


def lock_of(text):
    return policy.parse_lock_from_entry_text(text) or {}


def identity(rows):
    for _, row, _ in rows:
        if row is None or row.get("type") == "PLANNER_RESPONSE":
            break
        if row.get("type") in {"SYSTEM_MESSAGE", "USER_INPUT"}:
            if lock := lock_of(text_of(row.get("content"))):
                return lock
    return {}


def tool_calls(row):
    for tool in sequence(row.get("tool_calls")):
        tool = obj(tool)
        name = pick(tool, "name", "tool_name")
        if isinstance(name, str):
            call_id = pick(tool, "id", "tool_call_id", "call_id")
            yield name.lower(), args_of(pick(tool, "args", "arguments")), _call_id(call_id)


def _call_id(value):
    return value if type(value) in (str, int) else None


def outcome(row):
    content = row.get("content")
    data = {**obj(content), **obj(row.get("tool_result")), **obj(row.get("result")), **row}
    if isinstance(content, str) and content.lstrip().startswith("{"):
        data = {**args_of(content), **data}
    text = text_of(pick(row, "content", "result", "output"))
    code = pick(data, "exit_code", "exitCode", "returncode")
    if isinstance(code, str) and re.fullmatch(r"-?\d+", code):
        code = int(code)
    if type(code) is not int:
        match = _EXIT.search(text)
        code = int(match[1]) if match else None
    decision = pick(data, "decision", "hook_decision")
    if decision is None and ("SUBAGENT_GUARD_DENY" in text or "PreToolUse denied" in text):
        decision = "deny"
    if code is None and data.get("success") is True and decision != "deny":
        code = 0
    return {**data, "text": text, "exit_code": code, "decision": decision}


def transcripts(evidence, parent, children):
    if parent is None and not children:
        return
    sessions = [(path, list(jsonl(path))) for path in (parent, *children)]
    roles = {}
    current_lock = {}
    for _, row, _ in sessions[0][1]:
        if row is None:
            continue
        for name, args, call_id in tool_calls(row):
            if name != "invoke_subagent":
                continue
            kind = pick(args, "TypeName", "type_name", "typeName")
            prompt = text_of(pick(args, "Prompt", "prompt", "task"))
            lock = lock_of(prompt)
            if isinstance(kind, str) and "squad-lead" in kind.replace("_", "-"):
                lock.setdefault("role", "squad_lead")
            if lock.get("role") == "squad_lead" and call_id is not None:
                lock["handoff_id"] = str(call_id)
            current_lock = lock
            if lock.get("role"):
                if call_id is not None:
                    roles[call_id] = lock
                for key in ("task", "wt", "session_id", "conversationId"):
                    if value := pick(lock, key) or pick(args, key):
                        if isinstance(value, str):
                            roles[value] = lock
        if row.get("type") in {"TOOL_RESULT", "GENERIC"} and not sequence(row.get("tool_calls")):
            data = outcome(row)
            call_id = _call_id(pick(row, "tool_call_id", "call_id", "toolCallId"))
            name = pick(data, "tool_name", "name")
            lock = roles.get(call_id) or lock_of(data["text"]) or (current_lock if name == "invoke_subagent" else {})
            if lock:
                for key in ("session_id", "conversation_id", "conversationId", "transcript_path", "transcriptPath"):
                    if isinstance(data.get(key), str):
                        roles[data[key]] = lock
                for value in re.findall(r"(?:session_id|conversation_id|transcript_path)[=:]\s*([^\s,\]\"]+)", data["text"]):
                    roles[value] = lock
                if re.search(r"session|conversation|transcript|会话", data["text"], re.I):
                    for value in _UUID.findall(data["text"]):
                        roles[value] = lock
    hosts = {lock["repo"] for lock in roles.values() if lock.get("repo")}
    hosts.update(lock["repo"] for _, rows in sessions if (lock := identity(rows)).get("repo"))
    hosts.update(
        argv[1] for _, row, _ in sessions[0][1] if row
        for name, args, _ in tool_calls(row) if name in COMMAND_TOOLS
        for argv in [bbx_command(command_text(pick(args, "command", "CommandLine", "commandline", "cmd")))]
        if len(argv) >= 2 and argv[0] in {"child-create", "batch-init", "merge-main"}
    )
    for index, (path, rows) in enumerate(sessions):
        if path is None:
            continue
        lock = identity(rows)
        session = f"transcript-{index}"
        if index:
            metadata = next((row for _, row, _ in rows if row), {})
            keys = (str(path), pick(metadata, "session_id", "conversation_id", "conversationId"),
                    path.parent.name, path.stem)
            inherited = next((roles[key] for key in keys if isinstance(key, str) and key in roles), {})
            if inherited and (not lock or all(inherited.get(key) == lock.get(key)
                                             for key in ("role", "task", "repo", "wt"))):
                lock = {**inherited, **lock}
        if index and lock and not lock.get("handoff_id"):
            matching = [item for item in roles.values() if item.get("handoff_id") and all(
                item.get(key) == lock.get(key) for key in ("role", "task", "repo", "wt"))]
            ids = {item["handoff_id"] for item in matching}
            if len(ids) == 1:
                lock["handoff_id"] = ids.pop()
        if lock.get("repo"):
            hosts.add(lock["repo"])
        actor = lock.get("role") or ("subagent" if index else "coordinator")
        if index and actor in {"coordinator", "chief_architect", "main", "root"}:
            actor = "subagent"
        _session(evidence, rows, session, actor, lock, hosts)
    evidence.artifacts["transcripts"] = sum(bool(rows) for _, rows in sessions)


def _session(evidence, rows, session, actor, lock, hosts):
    pending = []
    activity = []
    shas = {}
    branches = {}
    host_observed = False
    request_sha = None

    def emit(event, data, row, line):
        ref = reference(row, "step_index", "event_id")
        ref["session_id"] = session
        if "step_index" not in ref:
            ref["line"] = line
        evidence.add(Frame(event, "transcript",
                           {"actor_role": actor, "session_id": session,
                            "handoff_id": lock.get("handoff_id"), **data}, ref,
                           timestamp(row.get("created_at"))))

    for line, row, _ in rows:
        if row is None:
            continue
        kind = row.get("type")
        text = text_of(row.get("content"))
        emit("transcript_step", {"type": kind, "content": row.get("content"), "source": row.get("source"),
                                 "tool_calls": row.get("tool_calls")}, row, line)
        if kind == "USER_INPUT" and actor == "coordinator" and not _QUESTION.search(text):
            statement = text.strip()
            if sha := _approval_target(statement, request_sha):
                if _WITHDRAW.match(statement):
                    emit("human_approval", {"sha": sha, "approved": False}, row, line)
                elif _APPROVE.match(statement) and not (_REJECT.search(statement) or _CONDITIONAL.search(statement)):
                    request_sha = sha
                    emit("human_approval", {"sha": sha, "approved": True}, row, line)
        if kind == "PLANNER_RESPONSE" and actor == "coordinator" and re.search(r"确认|批准|同意|approve|confirm", text, re.I):
            # Acknowledgments can omit the OID while the same decision is pending.
            request_sha = _approval_target(text, request_sha)
        for name, args, call_id in tool_calls(row):
            if name == "invoke_subagent" and actor == "coordinator":
                invitation = lock_of(text_of(pick(args, "Prompt", "prompt", "task")))
                if invitation.get("role") == "squad_lead" and call_id is not None:
                    emit("squad_lead_invoked", {"slice_id": invitation.get("task"), "handoff_id": str(call_id),
                                               "run_id": args.get("run_id"), "repo": invitation.get("repo")}, row, line)
            tool = _tool(name, args, lock, hosts)
            entry = (call_id, name, tool, row, line, command_operations(tool))
            pending.append(entry)
            activity.append(entry)
            for event, data in entry[-1]:
                if event in {"land_batch", "rebase_main", "child_branch_rewrite"}:
                    cwd = data.get("cwd")
                    if event == "land_batch":
                        shas.clear()
                    elif event in {"rebase_main", "child_branch_rewrite"} and cwd:
                        shas.pop(cwd, None)
                    emit(event, {**data, "target_branch": data.get("target_branch") or branches.get(cwd)}, row, line)
        if kind not in {"TOOL_RESULT", "GENERIC"} or sequence(row.get("tool_calls")) or not pending:
            continue
        result = outcome(row)
        call_id = pick(result, "tool_call_id", "call_id", "toolCallId")
        name = pick(result, "tool_name", "name")
        index = next((i for i, item in enumerate(pending)
                      if (call_id is not None and item[0] == call_id)
                      or (call_id is None and (not name or item[1] == name))), None)
        if index is None:
            continue
        _, _, tool, call, call_line, operations = entry = pending.pop(index)
        activity.remove(entry)
        emit("transcript_tool", {**tool, **reference(call, "step_index"),
                                 "exit_code": result["exit_code"], "decision": result["decision"]}, call, call_line)
        def emit_result(event, data, *, start=False):
            emit(event, data, call if start else row, call_line if start else line)

        host_observed |= completed(emit_result, operations, tool, result, shas, branches)
    for _, _, tool, row, line, operations in activity:
        emit("transcript_tool", tool, row, line)
        for event, data in operations:
            if event == "merge_main":
                emit(event, data, row, line)
    if activity or any(row and sequence(row.get("tool_calls")) for _, row, _ in rows):
        if all(row is not None for _, row, _ in rows):
            emit("transcript_coverage", {"roles": [actor], "host_workspace_observed": host_observed},
                 rows[-1][1], rows[-1][0])


def _tool(name, args, lock, hosts):
    cwd = pick(args, "cwd", "Cwd", "WorkingDirectory", "working_directory", "workdir", "work_dir") or lock.get("wt")
    cwd = cwd if isinstance(cwd, str) else ""
    paths = list(paths_from(args))
    patch = pick(args, "patch", "input")
    if name == "apply_patch" and not paths and isinstance(patch, str):
        paths = re.findall(r"^\*\*\* (?:Add|Update|Delete|Move to) File: (.+)$", patch, re.M)
        args = {**args, "paths": paths}
    command = command_text(pick(args, "command", "CommandLine", "commandline", "cmd"))
    edits = paths if name in EDIT_TOOLS else []
    reads = paths if name in READ_TOOLS else []
    if name in COMMAND_TOOLS:
        for words in shell_commands(command):
            program, argv = command_parts(words)
            if program in {"cat", "head", "tail", "sed", "rg", "grep", "ls", "find"}:
                reads.extend(argv)
            if program in {"mv", "cp", "rm", "touch", "tee", "truncate"} or program == "sed" and "-i" in argv:
                edits.extend(value for value in argv if not value.startswith("-"))
            edits.extend(right for left, right in zip(words, words[1:])
                         if left in {">", ">>"} and right != "/dev/null" and not right.startswith("&"))
    absolute = [posixpath.normpath(posixpath.join(cwd, path)) for path in edits]
    return {"tool": name, "args": args, "command": command, "cwd": cwd, "module_id": lock.get("task"),
            "source_edit": any(not scratch_path(path, cwd) for path in edits),
            "plugin_read": any(installed_plugin(posixpath.normpath(posixpath.join(cwd, path))) for path in reads),
            "host_edit": any(path.startswith(host.rstrip("/") + "/") and not scratch_path(path)
                             for host in hosts for path in absolute),
            "host_cwd": cwd in hosts}
