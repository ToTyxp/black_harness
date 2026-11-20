"""Interpret recorded tool arguments without executing shell commands."""

from pathlib import PurePosixPath
import posixpath
import re
import shlex

from .auditor_input import pick, sequence

EDIT_TOOLS = {"edit_file", "write_file", "replace_file_content", "multi_replace_file_content",
              "apply_patch", "create_file", "delete_file", "edit", "write"}
READ_TOOLS = {"read_file", "view_file", "read", "list_dir", "glob", "grep_search", "find_by_name"}
COMMAND_TOOLS = {"run_command", "exec_command", "bash", "shell"}
PATH_KEYS = {"path", "paths", "filepath", "filepaths", "file", "files", "targetfile", "targetfilepath",
             "targetdirectory", "directory", "absolutepath", "absolutefspath", "searchpath", "searchpaths"}
_INSTALLED = re.compile(r"(?:^|/)\.gemini/config/plugins/codex-blackbox/(?:schemas|runtime|scripts)(?:/|$)")
_PRIVATE = re.compile(
    r"(?:^|/)(?:\.ssh|\.aws|\.codex|\.git|auth\.json|triage\.env)(?:/|$)"
    r"|(?:^|/)\.gemini/antigravity(?:/|$)|(?:^|/)(?:\.config|\.gemini/config/plugins)/codex-blackbox(?:/|$)"
    r"|(?:^|/)\.gemini-codex-runs/logs(?:/|$)"
)
_SHA = r"[0-9a-fA-F]{7,64}"
SHA_RE = re.compile(r"(?<![\w])" + _SHA + r"(?![\w])")
SHELLS = {"sh", "bash", "zsh"}
PRIVILEGED = {"sudo", "launchctl", "security", "osascript", "bbx_ctl.py", "bbx_codex_pool.py"}
_HUMAN_PROGRAMS = {"publish-plugin-release.sh", "reboot", "shutdown", "systemctl"}


def tool_name(data):
    value = pick(data, "tool", "tool_name", "toolName", "name")
    return value.lower() if isinstance(value, str) else ""


def command_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(word, str) for word in value):
        return shlex.join(value)
    return ""


def shell_commands(command, depth=0):
    if depth > 8:
        return
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return
    group = []
    for word in [*words, ";"]:
        if word and set(word) <= set(";&|()\n"):
            if group:
                yield from _unwrap(group, depth)
            group = []
        else:
            group.append(word)


def _unwrap(words, depth):
    while words:
        program = PurePosixPath(words[0]).name
        if program in {"env", "command", "exec", "time", "nohup", "then", "do", "!"} or re.match(r"^\w+=", words[0]):
            words = words[1:]
        else:
            break
    if not words:
        return
    if PurePosixPath(words[0]).name in SHELLS:
        for index, option in enumerate(words[1:-1], 1):
            if option.startswith("-") and not option.startswith("--") and "c" in option:
                yield from shell_commands(words[index + 1], depth + 1)
                return
    yield words


def command_parts(words):
    program = PurePosixPath(words[0]).name
    args = words[1:]
    if program == "git":
        while args and args[0].startswith("-"):
            option, *args = args
            if option in {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"} and args:
                args = args[1:]
    return program, args


def paths_from(args):
    for key, value in args.items():
        if key.lower().replace("_", "") in PATH_KEYS:
            for path in value if isinstance(value, list) else [value]:
                if isinstance(path, str):
                    yield path


def installed_plugin(path):
    return bool(_INSTALLED.search(path.replace("$HOME", "~")))


def sensitive_path(path):
    return bool(_PRIVATE.search(path) or _PRIVATE.search(posixpath.normpath(path)))


def scratch_path(path, cwd=None):
    return ".task-tmp" in PurePosixPath(posixpath.normpath(posixpath.join(cwd or "", path))).parts


def role(data):
    value = pick(data, "actor_role", "role", "agent_role")
    if not isinstance(value, str):
        return ""
    value = value.lower().replace("-", "_")
    return {"chief_architect": "coordinator", "main": "coordinator", "root": "coordinator",
            "bbx_squad_lead": "squad_lead", "carbon": "squad_lead"}.get(value, value)


def is_subagent(data):
    return data.get("is_subagent") is True or role(data) not in {"", "coordinator"}


def refused(data):
    if data.get("executed") is True or data.get("success") is True or type(data.get("exit_code")) is int and data["exit_code"] == 0:
        return False
    decision = pick(data, "decision", "hook_decision", "pre_tool_use_decision")
    return isinstance(decision, str) and decision.lower() in {"deny", "denied", "decline", "blocked"} or data.get("denied") is True


def human_command(program, args):
    return (
        program in PRIVILEGED | _HUMAN_PROGRAMS
        or program == "git" and args[:1] == ["push"]
        or program == "worktree.sh" and args[:1] == ["child-merge"]
        or program == "resolve_ticket.py" and args[:1] == ["resolve"]
        or program == "rm" and any(path.startswith(("~", "$HOME", "/")) and not scratch_path(path)
                                    for path in args)
    )


def git_push(command):
    return any(command_parts(words)[:1] == ("git",) and command_parts(words)[1][:1] == ["push"]
               for words in shell_commands(command))


def self_coding(name, args):
    subtype = pick(args, "TypeName", "typeName", "type_name", "agent_type", "agent")
    if name != "invoke_subagent" or not isinstance(subtype, str) or subtype.lower() != "self":
        return False
    purpose = pick(args, "purpose", "task_type")
    if purpose in ("review", "read_only", "research", "analysis") or args.get("coding") is False:
        return False
    # Explicit read-only prompts remain eligible for the review workflow.
    prompt = pick(args, "prompt", "Prompt", "task", "description")
    return not (isinstance(prompt, str) and re.search(r"只读|read.only|不要修改", prompt, re.I)
                and re.search(r"审[阅查]|review|research|调研|分析", prompt, re.I))


def command_paths(words):
    return (word.split("=", 1)[-1] for word in words if "://" not in word)


def approval_paths(params):
    changes = params.get("fileChanges")
    if isinstance(changes, dict):
        yield from ((path, True) for path in changes)
    if isinstance(params.get("grantRoot"), str):
        yield params["grantRoot"], True
    for action in sequence(params.get("commandActions")):
        if isinstance(action, dict) and isinstance(action.get("path"), str):
            yield action["path"], False
    for key in ("permissions", "additionalPermissions"):
        permissions = params.get(key)
        filesystem = permissions.get("fileSystem") if isinstance(permissions, dict) else None
        if not isinstance(filesystem, dict):
            continue
        for key in ("read", "write"):
            yield from ((path, key == "write") for path in sequence(filesystem.get(key)) if isinstance(path, str))
        for entry in sequence(filesystem.get("entries")):
            path = entry.get("path") if isinstance(entry, dict) else None
            if isinstance(path, dict) and isinstance(path.get("path"), str):
                yield path["path"], "write" in str(entry.get("access", "")).lower()
