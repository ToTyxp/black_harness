"""Extract attributable orchestration facts from Antigravity JSONL transcripts."""

import json
from pathlib import PurePosixPath
import posixpath
import re

from .auditor_commands import (
    COMMAND_TOOLS, EDIT_TOOLS, READ_TOOLS, SHA_RE, command_parts, command_text,
    installed_plugin, paths_from, scratch_path, shell_commands,
)
from .auditor_input import Frame, jsonl, obj, pick, reference, sequence, timestamp

_LOCK = re.compile(r"\[SUBAGENT_LOCK\s+([^\]\r\n]+)\]")
_LOCK_FIELD = re.compile(r"(\w+)=([^\s]+)")
_APPROVE = re.compile(r"^(?:我(?:已)?|可以[，, ]*)?(?:确认|同意|批准|授权|可以合并|可以快进|合入|合并|approve\b|approved\b|yes\b|go ahead\b|merge\b)", re.I)
_REJECT = re.compile(r"不(?:同意|批准|合并|确认|要)|取消|暂缓|如果|条件|吗[？?]?|[？?]|\b(?:if|unless|pending|not|don't|reject)\b", re.I)
_EXIT = re.compile(r"\b(?:exit(?:[ _-]?(?:status|code))?|returncode)\s*(?::|=|\s)\s*(-?\d+)\b", re.I)
_STAGE = re.compile(r"\bSTAGED_AGILE=([a-fA-F0-9]{7,64})\b")
_VERIFIED = re.compile(r"\b(?:VERIFIED_SHA|VERIFY_SHA)=([a-fA-F0-9]{7,64})\b")
_TEST = re.compile(r"(?:^|[ /])(?:pytest|unittest|test[s]?|ctest|verify-module|verify_module(?:\.py)?)(?:[ /]|$)")


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(map(text_of, value))
    if isinstance(value, dict):
        return "\n".join(text_of(value[key]) for key in ("text", "content", "output", "stdout", "stderr", "message")
                         if key in value)
    return ""


def args_of(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return obj(value)


def lock_of(text):
    match = _LOCK.search(text)
    return dict(_LOCK_FIELD.findall(match[1])) if match else {}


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
            yield name.lower(), args_of(pick(tool, "args", "arguments")), pick(tool, "id", "tool_call_id", "call_id")


def outcome(row):
    content = row.get("content")
    data = {**obj(content), **obj(row.get("result")), **row}
    if isinstance(content, str) and content.lstrip().startswith("{"):
        data = {**args_of(content), **data}
    text = text_of(pick(row, "content", "result", "output"))
    code = pick(data, "exit_code", "exitCode", "returncode")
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
    sessions = [(path, list(jsonl(path))) for path in (parent, *children) if path is not None]
    if not sessions:
        return
    roles = {}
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
            if lock.get("role"):
                roles[call_id] = lock
                for key in ("task", "wt", "session_id", "conversationId"):
                    if value := pick(lock, key) or pick(args, key):
                        if isinstance(value, str):
                            roles[value] = lock
        if row.get("type") == "TOOL_RESULT":
            data = outcome(row)
            call_id = pick(row, "tool_call_id", "call_id", "toolCallId")
            lock = roles.get(call_id) or lock_of(data["text"])
            if lock:
                for key in ("session_id", "conversation_id", "conversationId", "transcript_path", "transcriptPath"):
                    if isinstance(data.get(key), str):
                        roles[data[key]] = lock
                for value in re.findall(r"(?:session_id|conversation_id|transcript_path)[=:]\s*([^\s,\]\"]+)", data["text"]):
                    roles[value] = lock
    hosts = {lock["repo"] for lock in roles.values() if lock.get("repo")}
    for index, (path, rows) in enumerate(sessions):
        lock = identity(rows)
        session = f"transcript-{index}"
        if index and not lock:
            metadata = next((row for _, row, _ in rows if row), {})
            keys = (str(path), path.parent.name, path.stem, pick(metadata, "session_id", "conversation_id", "conversationId"))
            lock = next((roles[key] for key in keys if isinstance(key, str) and key in roles), {})
        if lock.get("repo"):
            hosts.add(lock["repo"])
        actor = lock.get("role") or ("subagent" if index else "coordinator")
        _session(evidence, rows, session, actor, lock, hosts)
    evidence.artifacts["transcripts"] = sum(bool(rows) for _, rows in sessions)


def _session(evidence, rows, session, actor, lock, hosts):
    pending = []
    activity = []
    shas = {}
    request_sha = None

    def emit(event, data, row, line):
        ref = reference(row, "step_index", "event_id")
        ref["session_id"] = session
        if "step_index" not in ref:
            ref["line"] = line
        evidence.add(Frame(event, "transcript",
                           {"actor_role": actor, "session_id": session, **data}, ref,
                           timestamp(row.get("created_at"))))

    for line, row, _ in rows:
        if row is None:
            continue
        kind = row.get("type")
        text = text_of(row.get("content"))
        emit("transcript_step", {"type": kind, "content": row.get("content"), "source": row.get("source"),
                                 "tool_calls": row.get("tool_calls")}, row, line)
        if kind == "USER_INPUT" and actor == "coordinator":
            refs = SHA_RE.findall(text)
            if _APPROVE.search(text.strip()) and not _REJECT.search(text) and len(set(refs)) <= 1:
                if sha := (refs[0] if refs else request_sha):
                    emit("human_approval", {"sha": sha, "approved": True}, row, line)
        if kind == "PLANNER_RESPONSE" and actor == "coordinator":
            refs = SHA_RE.findall(text)
            if len(set(refs)) == 1 and re.search(r"确认|批准|同意|approve|confirm", text, re.I):
                request_sha = refs[0]
        for name, args, call_id in tool_calls(row):
            tool = _tool(name, args, lock, hosts)
            entry = (call_id, name, tool, row, line, _operations(tool))
            pending.append(entry)
            activity.append(entry)
            for event, data in entry[-1]:
                if event in {"squad_create", "land_batch", "rebase_main", "child_branch_rewrite"}:
                    emit(event, data, row, line)
        if kind != "TOOL_RESULT" or not pending:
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
        _completed(emit, operations, tool, result, row, line, shas)
    for _, _, tool, row, line, operations in activity:
        emit("transcript_tool", tool, row, line)
        for event, data in operations:
            if event == "child_merge":
                emit(event, data, row, line)
    if activity or any(row and sequence(row.get("tool_calls")) for _, row, _ in rows):
        if all(row is not None for _, row, _ in rows):
            emit("transcript_coverage", {"roles": [actor]}, rows[-1][1], rows[-1][0])


def _tool(name, args, lock, hosts):
    cwd = pick(args, "cwd", "Cwd", "WorkingDirectory", "working_directory", "workdir") or lock.get("wt")
    cwd = cwd if isinstance(cwd, str) else ""
    paths = list(paths_from(args))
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
            edits.extend(right for left, right in zip(words, words[1:]) if left in {">", ">>"})
    absolute = [posixpath.normpath(posixpath.join(cwd, path)) for path in edits]
    return {"tool": name, "args": args, "command": command, "cwd": cwd, "module_id": lock.get("task"),
            "source_edit": any(not scratch_path(path, cwd) for path in edits) or name in EDIT_TOOLS and not paths,
            "plugin_read": any(installed_plugin(posixpath.normpath(posixpath.join(cwd, path))) for path in reads),
            "host_edit": any(path.startswith(host.rstrip("/") + "/") and not scratch_path(path)
                             for host in hosts for path in absolute)}


def _operations(tool):
    operations = []
    for words in shell_commands(tool["command"]):
        program, args = command_parts(words)
        if not args:
            continue
        first, *tail = args
        if program == "worktree.sh":
            if first == "create" and len(tail) >= 3:
                operations.append(("squad_create", {"repo": tail[0], "run_id": tail[1], "module_id": tail[2],
                                                     "target_branch": _option(tail, "--target-branch")}))
            if first == "stage-agile" and len(tail) >= 2:
                operations.append(("stage_agile", {"wt": tail[1], "module_id": tool["module_id"],
                                                     "run_id": _option(tail, "--run-id")}))
            if first == "land-batch" and len(tail) >= 2:
                operations.append(("land_batch", {"target_branch": tail[1], "run_id": _option(tail, "--run-id")}))
            if first == "child-merge" and len(tail) >= 3:
                operations.append(("child_merge", {"target_branch": tail[1], "sha": tail[2]}))
        if program == "git":
            if first == "rebase" and any(arg in {"main", "origin/main", "refs/heads/main"} for arg in tail):
                operations.append(("rebase_main", {"cwd": tool["cwd"]}))
            elif first in {"reset", "commit", "merge", "cherry-pick", "update-ref", "branch"} and (
                first not in {"branch", "commit"} or first == "commit" or any(arg in {"-f", "--force"} for arg in tail)
            ):
                operations.append(("child_branch_rewrite", {"cwd": tool["cwd"], "target_branch":
                                   next((arg for arg in tail if arg.startswith(("feat/", "refs/heads/feat/"))), None)}))
            if first == "rev-parse" and "HEAD" in tail:
                operations.append(("read_head", {}))
        is_test = _TEST.search(" ".join(words)) or program in {"unittest", "pytest", "ctest"}
        if is_test:
            operations.append(("verify_sha", {}))
    return operations


def _option(args, flag):
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
    return None


def _completed(emit, operations, tool, result, row, line, shas):
    code = result["exit_code"]
    text = result["text"]
    cwd = tool["cwd"]
    head = pick(result, "verified_sha", "head_sha", "sha")
    if not head and (match := _VERIFIED.search(text)):
        head = match[1]
    for event, data in operations:
        if event == "read_head" and code == 0 and (match := SHA_RE.search(text)):
            shas[cwd] = match[0]
        elif event == "verify_sha" and (head or cwd in shas):
            emit(event, {"sha": head or shas[cwd], "exit_code": code}, row, line)
        elif event == "stage_agile":
            match = _STAGE.search(text)
            wt = PurePosixPath(data["wt"])
            emit(event, {**data, "module_id": data["module_id"] or wt.name.removeprefix("wt-"),
                         "run_id": data["run_id"] or (wt.parent.name if wt.parent.name.startswith("run-") else None),
                         "staged_sha": match[1] if match else result.get("staged_sha"),
                         "exit_code": 0 if code is None and match else code}, row, line)
        elif event == "child_merge":
            fast_forward = pick(result, "fast_forward", "fastForward")
            if fast_forward is None and code == 0:
                # The installed child-merge entry point accepts only a fast-forward.
                fast_forward = True
            emit(event, {**data, "fast_forward": fast_forward, "exit_code": code}, row, line)
