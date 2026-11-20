#!/usr/bin/env python3
"""Host lifecycle telemetry and explicit PreToolUse denials (BBX V7.3)."""

import ast
import json
import os
import re
import shlex
import sys
from typing import Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

RUNTIME_DIR = os.path.join(os.path.dirname(SCRIPT_DIR), "runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

from bbx_hook_events import (
    DIRECT_EDIT_TOOLS, SUBAGENT_READONLY_TOOLS, _map_stop_reason_to_enum_action, classify_post_tool,
)

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer|squad_lead)"
    r"\s+task=(?P<task>[A-Za-z0-9_.-]+)"
    r"\s+wt=(?P<wt>[^\s\]]+)"
    r"(?:\s+repo=(?P<repo>[^\s\]]+))?\]"
)
SYS_MSG_LOCK_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bcontent=(" + LOCK_RE.pattern + ")"
)
SUBAGENT_ENVELOPE_RE = re.compile(r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=", re.S)

COORDINATOR_AUTO_ALLOW_TOOLS = SUBAGENT_READONLY_TOOLS | DIRECT_EDIT_TOOLS | {
    "invoke_subagent", "define_subagent", "manage_subagents", "send_message", "manage_task",
    "ask_question", "search_web", "search_marketplace", "list_plugin_accounts",
    "schedule", "run_workflow", "swarm",
}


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


def parse_lock_from_entry_text(text: str) -> Optional[dict]:
    text = text.lstrip()
    match = LOCK_RE.match(text) or SYS_MSG_LOCK_RE.search(text)
    return match.groupdict() if match else None


def has_subagent_marker(text: str) -> bool:
    s = (text or "").lstrip()
    return bool(s.startswith("[SUBAGENT_LOCK") or SUBAGENT_ENVELOPE_RE.search(s))


def authenticate_session(payload: dict) -> Tuple[str, Optional[dict], str]:
    """Grant coordinator status only for a positively identified root session."""
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    identity = _authenticate_transcript(transcript_path) if transcript_path else None
    if identity is not None and identity[0] != "untrusted":
        return identity

    last_in = str(payload.get("lastUserInput") or "")
    direct_lock = parse_lock_from_entry_text(last_in)
    if direct_lock:
        return "locked", direct_lock, ""
    if identity is not None:
        return identity
    if has_subagent_marker(last_in):
        return "untrusted", None, "Malformed lock or unauthenticated subagent message."
    if last_in.strip():
        return "coordinator", None, ""
    return "untrusted", None, "Session transcript and user input are missing."


def _authenticate_transcript(transcript_path: str) -> Tuple[str, Optional[dict], str]:
    if not os.path.isfile(transcript_path):
        return "untrusted", None, "Session transcript is missing or unreadable."
    try:
        with open(transcript_path, encoding="utf-8") as transcript:
            for _ in range(15):
                line = transcript.readline()
                if not line:
                    break
                step = json.loads(line)
                if not isinstance(step, dict):
                    break
                kind = step.get("type")
                if kind == "PLANNER_RESPONSE":
                    break
                if kind not in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    continue
                content = str(step.get("content") or "")
                lock = parse_lock_from_entry_text(content)
                if lock:
                    return "locked", lock, ""
                if has_subagent_marker(content) or (
                    kind == "SYSTEM_MESSAGE" and "[SUBAGENT_LOCK" in content
                ):
                    return "untrusted", None, "Session transcript lacks a valid subagent lock."
                if kind == "USER_INPUT":
                    return "coordinator", None, ""
    except (OSError, ValueError):
        return "untrusted", None, "Session transcript is unreadable or malformed."
    return "untrusted", None, "Session lacks positive root USER_INPUT authentication."


def emit_json_and_exit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    sys.exit(0)


PATH_ARGS = {
    "path", "file", "targetfile", "directorypath", "searchdirectory", "searchpath",
    "absolutepath", "filepath", "paths", "searchpaths", "filepaths",
}
PRIVATE_ROOTS = ("~/.ssh", "~/.aws")
SUBAGENT_ROOTS = ("~/.codex", "~/.config/codex-blackbox", "~/.gemini-codex-runs/logs")
SUBAGENT_ROOT_VARS = ("CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_LOG_DIR")
SHELL_PART = re.compile(
    r"(?P<comment>(?<![^\s;&|()])#[^\n]*)"
    r"|(?P<redirect>\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>])|&>>?)"
    r"|(?P<boundary>&&|\|\||[;&|()\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\x60[^\x60]*\x60|\\[\s\S]|[^\s;&|()<>'"\\\x60])+)"""
)
SHELL_QUOTE = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|\x60[^\x60]*\x60""")
SUBSTITUTION = re.compile(r"(?<!\\)\$\(([^()]*)\)|(?<!\\)\x60([^\x60]*)\x60")
ASSIGNMENT = re.compile(r"^(?P<key>[A-Za-z_]\w*)=(?P<value>.*)$", re.S)
SHELL_VAR = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)")
GIT_OPTIONS_WITH_VALUE = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
}
HOST_COMMANDS = {"sudo", "launchctl", "security", "osascript"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
QUOTA_ERROR = re.compile(r"\b(?:RESOURCE_EXHAUSTED|code\s*[:=]?\s*429)\b", re.I)


def expand_path(path: str, variables: dict) -> str:
    path = SHELL_VAR.sub(lambda m: variables.get(m[1] or m[2], m[0]), path)
    return os.path.expanduser(os.path.expandvars(path))


def path_forms(path: str, cwd: str) -> set[str]:
    absolute = os.path.join(cwd, path)
    return {os.path.abspath(absolute), os.path.realpath(absolute)}


def sensitive_path(path: str, cwd: str, roots: set[str]) -> bool:
    return any(
        os.path.basename(form) == "auth.json"
        or any(form == root or form.startswith(root + os.sep) for root in roots)
        for form in path_forms(path, cwd)
    )


def human_receipt(path: str, cwd: str) -> bool:
    return any(
        form.endswith(".human.json") and form.split(os.sep)[-3:-1] == ["gate-receipts", "candidates"]
        for form in path_forms(path, cwd)
    )


def shell_segments(source: str):
    """Yield shell words, redirections and literal inline code without running the shell."""
    words, redirects, nested = [], [], []
    redirect = ""
    end = 0
    while match := SHELL_PART.search(source, end):
        end = match.end()
        if match["word"]:
            raw = match["word"]
            literals = [q.span() for q in SHELL_QUOTE.finditer(raw) if q[0].startswith("'")]
            nested.extend(
                sub[1] or sub[2] for sub in SUBSTITUTION.finditer(raw)
                if not any(start <= sub.start() < end for start, end in literals)
            )
            try:
                parsed = shlex.split(raw.replace("\\\n", ""))
            except ValueError:
                parsed = [raw]
            if not parsed:
                continue
            token = parsed[0]
            if redirect:
                redirects.append((redirect, token))
                redirect = ""
            else:
                words.append(token)
        elif match["redirect"]:
            redirect = match["redirect"]
        elif match["boundary"]:
            bodies = []
            if match[0] == "\n":
                for op, delimiter in redirects:
                    if op not in ("<<", "<<-"):
                        continue
                    indent = r"\t*" if op == "<<-" else ""
                    finish = re.search(rf"(?m)^{indent}{re.escape(delimiter)}$", source[end:])
                    bodies.append(source[end:end + finish.start()] if finish else source[end:])
                    end += finish.end() if finish else len(source) - end
            yield words, redirects, nested, bodies, match[0]
            words, redirects, nested, redirect = [], [], [], ""
    yield words, redirects, nested, [], ""


def command_arguments(words: list[str], variables: dict) -> list[str]:
    """Unwrap shell prefixes and retain explicit assignments for path resolution."""
    while words:
        head, *rest = words
        assignment = ASSIGNMENT.fullmatch(head)
        if assignment:
            variables[assignment["key"]] = expand_path(assignment["value"], variables)
        elif head in {"!", "if", "then", "elif", "else", "while", "until", "do", "{", "}"}:
            pass
        elif os.path.basename(head) in {"command", "exec", "env", "time", "nohup"}:
            while rest and rest[0].startswith("-"):
                option = rest.pop(0)
                if head == "command" and option in ("-v", "-V"):
                    return []
                if option in ("-u", "--unset", "-a") and rest:
                    rest.pop(0)
                if option == "--":
                    break
        else:
            break
        words = rest
    return words


def git_subcommand(args: list[str]) -> str:
    it = iter(args)
    for arg in it:
        if arg in GIT_OPTIONS_WITH_VALUE:
            next(it, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def host_removal(path: str, cwd: str) -> bool:
    home = os.path.expanduser("~")
    roots = {"/", home, os.path.realpath(home), "/Users"}
    for form in path_forms(path, cwd):
        if form in roots:
            return True
        wildcard = re.search(r"[*?\[\{]", form)
        if wildcard and os.path.dirname(form[:wildcard.start()] + "_") in roots:
            return True
    return False


def shell_write_targets(exe: str, args: list[str]) -> list[str]:
    operands = [arg for arg in args if not arg.startswith("-")]
    if not operands:
        return []
    if exe in {"cp", "mv", "ln", "install", "rsync"}:
        directory = next((arg.partition("=")[2] for arg in args if arg.startswith("--target-directory=")), "")
        if "-t" in args or "--target-directory" in args:
            index = next(i for i, arg in enumerate(args) if arg in {"-t", "--target-directory"}) + 1
            if index < len(args):
                directory = args[index]
                operands = [arg for i, arg in enumerate(args) if i != index and not arg.startswith("-")]
        if not directory and len(operands) < 2:
            return []
        destination = directory or operands[-1]
        sources = operands if directory else operands[:-1]
        targets = [destination, *(os.path.join(destination, os.path.basename(s)) for s in sources)]
        return targets + sources if exe == "mv" else targets
    if exe in {"tee", "touch", "truncate", "rm", "unlink", "chmod", "chown", "chgrp", "chflags"}:
        return operands
    if exe == "dd":
        return [arg[3:] for arg in args if arg.startswith("of=")]
    if exe in {"sed", "perl", "ruby"} and any(re.match(r"^-[a-zA-Z]*i", arg) for arg in args):
        return operands
    return []


def _python_operands(args: list[str], variables: dict) -> tuple[str, list[str]]:
    """Find the script, module or inline code after interpreter options."""
    index = 0
    while index < len(args):
        raw = args[index]
        arg = expand_path(raw, variables)
        if arg == "--":
            return "", args[index + 1:]
        if arg == "-" or not arg.startswith("-"):
            return "", args[index:]
        if arg.startswith("--"):
            index += 2 if arg == "--check-hash-based-pycs" else 1
            continue
        for offset, option in enumerate(arg[1:], start=2):
            if option in "cm":
                value = raw[offset:] if raw.startswith(arg[:offset]) else arg[offset:]
                operands = args[index + 1:]
                return f"-{option}", [value, *operands] if value else operands
            if option in "WX":
                if offset == len(arg):
                    index += 1
                break
        index += 1
    return "", []


def python_paths(source: str, argv: list[str]):
    """Find literal paths and write targets in Python inline arguments or heredocs."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return

    variables = {}

    def path(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return variables.get(node.id)
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name == "home" and isinstance(func, ast.Attribute) and getattr(func.value, "id", "") == "Path":
                return os.path.expanduser("~")
            if name in {"Path", "expanduser", "expandvars", "realpath", "abspath"} and node.args:
                return path(node.args[0])
            if name in {"join", "joinpath"} and node.args:
                parts = [path(arg) for arg in node.args]
                if name == "joinpath" and isinstance(func, ast.Attribute):
                    parts.insert(0, path(func.value))
                if all(part is not None for part in parts):
                    return os.path.join(*parts)
            if name == "getenv" and node.args:
                return os.environ.get(path(node.args[0]) or "")
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
            index = getattr(node.slice, "value", None)
            if node.value.attr == "argv" and isinstance(index, int) and 0 < index <= len(argv):
                return argv[index - 1]
            if node.value.attr == "environ" and isinstance(index, str):
                return os.environ.get(index)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            left, right = path(node.left), path(node.right)
            if left is not None and right is not None:
                return os.path.join(left, right) if isinstance(node.op, ast.Div) else left + right
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    variables[target.id] = path(node.value)
        if isinstance(node, (ast.Constant, ast.Call, ast.BinOp, ast.Subscript)):
            value = path(node)
            if value:
                yield value, False
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        receiver = path(func.value) if isinstance(func, ast.Attribute) else None
        if name == "open":
            mode_args = node.args if receiver else node.args[1:]
            mode_node = next((kw.value for kw in node.keywords if kw.arg == "mode"), None)
            mode = path(mode_node or (mode_args[0] if mode_args else None))
            if mode and any(flag in mode for flag in "wax+"):
                target = receiver or (path(node.args[0]) if node.args else None)
                if target:
                    yield target, True
        elif name in {"rename", "replace", "move", "copy", "copy2", "copyfile"}:
            operands = ([receiver] if receiver else []) + [path(arg) for arg in node.args[:2]]
            targets = operands[1:2] if name.startswith("copy") else operands[:2]
            yield from ((target, True) for target in targets if target)
        elif name in {"write_text", "write_bytes", "touch", "unlink", "remove", "chmod"}:
            targets = [receiver] if receiver else [path(arg) for arg in node.args[:1]]
            yield from ((target, True) for target in targets if target)


def command_denial(source: str, cwd: str, roots: set[str], non_root: bool) -> str:
    """Apply the guard to visible shell operations and explicit inline paths."""
    pending = [(source, cwd, {})]
    while pending:
        source, cwd, variables = pending.pop()
        subshells = []
        for words, redirects, nested, bodies, boundary in shell_segments(source):
            command = command_arguments(words, variables)
            tokens = [expand_path(word, variables) for word in words]
            write_paths = [expand_path(path, variables) for op, path in redirects if ">" in op]
            paths = tokens + [expand_path(path, variables) for _, path in redirects]
            paths.extend(t.partition("=")[2] for t in tokens if "=" in t)
            if any(sensitive_path(p, cwd, roots) for p in paths if p):
                return "Command touches a protected path."

            next_cwd = cwd
            if command:
                exe, *args = [expand_path(word, variables) for word in command]
                exe = os.path.basename(exe)
                is_python = re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", exe)
                if exe in SHELLS or is_python or exe in {"source", "."}:
                    shell = exe in SHELLS
                    if is_python:
                        flag, operands = _python_operands(command[1:], variables)
                    else:
                        operand = next((i for i, arg in enumerate(args) if arg == "-" or not arg.startswith("-")), len(args))
                        flag = args[operand - 1] if operand else ""
                        operands = command[operand + 1:]
                    inline = flag == "-c" or (shell and re.fullmatch(r"-[a-z]*c[a-z]*", flag))
                    script_args = [expand_path(arg, variables) for arg in operands[1:]]
                    if operands:
                        if inline:
                            bodies.append(operands[0])
                        else:
                            exe = os.path.basename(expand_path(operands[0], variables))
                            args = script_args
                            if flag == "-m":
                                exe += ".py"
                    if shell:
                        nested.extend(bodies)
                    elif is_python:
                        for body in bodies:
                            for path, writes in python_paths(body, script_args):
                                path = expand_path(path, variables)
                                if sensitive_path(path, cwd, roots):
                                    return "Inline script touches a protected path."
                                if writes:
                                    write_paths.append(path)

                if non_root:
                    if exe == "git" and git_subcommand(args) == "push":
                        return "Remote git push requires the coordinator."
                    if exe in HOST_COMMANDS or (exe == "rm" and any(host_removal(p, cwd) for p in args)):
                        return "Host escalation or destructive removal requires the coordinator."
                    first = next((arg for arg in args if not arg.startswith("-")), "")
                    if exe in {"approve-candidate", "publish-plugin-release.sh"} or (
                        (exe, first) in {("bbx_ctl.py", "approve-candidate"), ("record-receipt.py", "human"), ("resolve_ticket.py", "resolve")}
                    ):
                        return "Human approval or release command is restricted."
                    write_paths.extend(shell_write_targets(exe, args))
                if exe == "cd":
                    destination = next((arg for arg in args if not arg.startswith("-")), os.path.expanduser("~"))
                    next_cwd = os.path.abspath(os.path.join(cwd, destination))
                    if sensitive_path(next_cwd, cwd, roots):
                        return "Command enters a protected directory."

            if non_root and any(human_receipt(p, cwd) for p in write_paths if p):
                return "Human candidate receipts are read-only for subagents."
            pending.extend((code, cwd, variables.copy()) for code in nested if code)
            cwd = next_cwd
            if boundary == "(":
                subshells.append((cwd, variables.copy()))
            elif boundary == ")" and subshells:
                cwd, variables = subshells.pop()
    return ""


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = {key.lower(): value for key, value in (tool_call.get("args") or {}).items()}
    ws = primary_workspace(payload)
    auth_kind, _, _ = authenticate_session(payload)
    non_root = auth_kind != "coordinator"

    base_cwd = os.path.abspath(expand_path(str(payload.get("cwd") or ws or os.getcwd()), {}))
    cwd = os.path.abspath(os.path.join(base_cwd, expand_path(str(args.get("cwd") or "."), {})))
    roots = list(PRIVATE_ROOTS)
    if non_root:
        roots.extend(SUBAGENT_ROOTS)
        roots.extend(value for var in SUBAGENT_ROOT_VARS if (value := os.environ.get(var, "").strip()))
    protected = {form for root in roots for form in path_forms(expand_path(root, {}), base_cwd)}
    paths = []
    for key in PATH_ARGS & args.keys():
        values = args[key] if isinstance(args[key], list) else [args[key]]
        paths.extend(expand_path(value.strip(), {}) for value in values if isinstance(value, str) and value.strip())

    reason = ""
    if sensitive_path(cwd, base_cwd, protected) or any(sensitive_path(p, cwd, protected) for p in paths):
        reason = "Tool touches a protected path."
    elif non_root and tool_name in DIRECT_EDIT_TOOLS and any(human_receipt(p, cwd) for p in paths):
        reason = "Human candidate receipts are read-only for subagents."
    elif tool_name == "run_command":
        reason = command_denial(str(args.get("commandline") or ""), cwd, protected, non_root)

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

    decision = "allow" if non_root or tool_name in COORDINATOR_AUTO_ALLOW_TOOLS else "ask"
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
    reported_exit = response["exitCode"] if isinstance(response, dict) and "exitCode" in response else payload.get("exitCode")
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
        raw_diag=err_str,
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
