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
_EXIT = re.compile(r"\b(?:exit(?:ed with)?(?:[ _-]+(?:status|code))?|returncode)\s*(?::|=|\s)\s*(-?\d+)\b", re.I)
_STAGE = re.compile(r"\bSTAGED_AGILE=([a-fA-F0-9]{7,64})\b")
_VERIFIED = re.compile(r"\b(?:VERIFIED_SHA|VERIFY_SHA)=([a-fA-F0-9]{7,64})\b")
_MERGED = re.compile(r"\bMERGED_MAIN=([a-fA-F0-9]{7,64})\b")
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
        for words in shell_commands(command_text(pick(args, "command", "CommandLine", "commandline", "cmd")))
        for program, argv in [command_parts(words)]
        if program == "worktree.sh" and len(argv) >= 2 and argv[0] in {"child-create", "create", "child-merge"}
    )
    for index, (path, rows) in enumerate(sessions):
        if path is None:
            continue
        lock = identity(rows)
        session = f"transcript-{index}"
        if index and not lock:
            metadata = next((row for _, row, _ in rows if row), {})
            keys = (str(path), path.parent.name, path.stem, pick(metadata, "session_id", "conversation_id", "conversationId"))
            lock = next((roles[key] for key in keys if isinstance(key, str) and key in roles), {})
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
            if re.search(r"确认|批准|同意|approve|confirm", text, re.I):
                request_sha = refs[0] if len(set(refs)) == 1 else None
        for name, args, call_id in tool_calls(row):
            tool = _tool(name, args, lock, hosts)
            entry = (call_id, name, tool, row, line, _operations(tool))
            pending.append(entry)
            activity.append(entry)
            for event, data in entry[-1]:
                if event in {"squad_create", "land_batch", "rebase_main", "child_branch_rewrite"}:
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

        host_observed |= _completed(emit_result, operations, tool, result, shas, branches)
    for _, _, tool, row, line, operations in activity:
        emit("transcript_tool", tool, row, line)
        for event, data in operations:
            if event == "child_merge":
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


def _operations(tool):
    operations = []
    for words in shell_commands(tool["command"]):
        program, args = command_parts(words)
        if not args:
            continue
        first, *tail = args
        if program == "worktree.sh":
            if first == "child-create" and len(tail) >= 2:
                operations.append(("child_create", {"repo": tail[0], "target_branch": tail[1]}))
            if first == "create" and len(tail) >= 3:
                operations.append(("squad_create", {"repo": tail[0], "run_id": tail[1], "module_id": tail[2],
                                                     "target_branch": _option(tail, "--target-branch")}))
            if first == "stage-agile" and len(tail) >= 2:
                wt_arg = tail[1] if not tail[1].startswith("$") else (tool["cwd"] or tail[1])
                wt_path = PurePosixPath(wt_arg)
                inferred_run = wt_path.parent.name if wt_path.name.startswith("wt-") and wt_path.parent.name else None
                operations.append(("stage_agile", {"wt": wt_arg, "module_id": tool["module_id"],
                                                     "run_id": _option(tail, "--run-id") or inferred_run}))
            if first == "land-batch" and len(tail) >= 2:
                operations.append(("land_batch", {"target_branch": tail[1], "run_id": _option(tail, "--run-id")}))
            if first == "child-merge" and len(tail) >= 3:
                operations.append(("child_merge", {"target_branch": tail[1], "sha": tail[2]}))
        if program == "git":
            cwd = _option(words, "-C") or tool["cwd"]
            cwd = posixpath.normpath(posixpath.join(tool["cwd"], cwd)) if cwd != tool["cwd"] else cwd
            if first == "rebase" and any(arg in {"main", "origin/main", "refs/heads/main"} for arg in tail):
                operations.append(("rebase_main", {"cwd": cwd}))
            elif first in {"reset", "commit", "merge", "cherry-pick", "update-ref", "branch"} and (
                first not in {"branch", "commit"} or first == "commit" or any(arg in {"-f", "--force"} for arg in tail)
            ):
                operations.append(("child_branch_rewrite", {"cwd": cwd, "target_branch":
                                   next((arg for arg in tail if arg.startswith(("feat/", "refs/heads/feat/"))), None)}))
            if first == "rev-parse" and "HEAD" in tail:
                operations.append(("read_head", {"cwd": cwd}))
            if first == "status" and cwd == tool["cwd"] and tool["host_cwd"]:
                operations.append(("read_main_status", {}))
        is_test = program in {"unittest", "pytest", "ctest", "verify-module", "verify_module.py"} or (
            program.startswith("python") and any(PurePosixPath(word).name in
                {"unittest", "pytest", "verify_module.py"} for word in args)
        ) or (program in {"make", "npm", "pnpm", "yarn", "cargo", "go", "uv"} and "test" in args)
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


def _completed(emit, operations, tool, result, shas, branches):
    code = result["exit_code"]
    text = result["text"]
    cwd = tool["cwd"]
    head = pick(result, "verified_sha", "head_sha", "sha")
    if not head and (match := _VERIFIED.search(text)):
        head = match[1]
    host_observed = False
    for event, data in operations:
        if event == "child_create" and code == 0:
            path = next((line.strip() for line in text.splitlines() if line.startswith("/")), None)
            if path and path != data["repo"]:
                branches[path] = data["target_branch"]
                host_observed = True
                emit(event, {**data, "worktree": path})
        elif event == "read_main_status" and code == 0:
            match = re.search(r"^## ([^\s.]+)(?:\.\.\..*)?$", text, re.M)
            if match:
                dirty = bool(re.search(r"^(?:[ MADRCU?!]{2}|!!)\s+\S", text, re.M))
                emit("main_checkout_check", {"branch": match[1], "clean": not dirty})
        elif event == "read_head" and code == 0 and (match := SHA_RE.search(text)):
            shas[data["cwd"]] = match[0]
        elif event == "verify_sha" and (head or cwd in shas):
            emit(event, {"sha": head or shas[cwd], "exit_code": code})
        elif event == "stage_agile":
            match = _STAGE.search(text)
            wt = PurePosixPath(data["wt"])
            emit(event, {**data, "module_id": data["module_id"] or wt.name.removeprefix("wt-"),
                         "run_id": data["run_id"] or (wt.parent.name if wt.name.startswith("wt-") else None),
                         "staged_sha": match[1] if match else result.get("staged_sha"),
                         "exit_code": 0 if code is None and match else code})
        elif event == "child_merge":
            fast_forward = pick(result, "fast_forward", "fastForward")
            merged = _MERGED.search(text)
            if code is None and merged:
                code = 0
            if fast_forward is None and code == 0:
                # The installed child-merge entry point accepts only a fast-forward.
                fast_forward = True
            emit(event, {**data, "fast_forward": fast_forward, "exit_code": code,
                         "merged_sha": merged[1] if merged else None}, start=True)
    return host_observed
