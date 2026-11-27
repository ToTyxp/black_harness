"""Interpret recorded tool arguments without executing shell commands."""

from pathlib import PurePosixPath
import posixpath
import re
import shlex

from .auditor_input import pick
from .runtime_contract import git_fence, policy, pool_approval, shell_guard

EDIT_TOOLS = {"edit_file", "write_file", "replace_file_content", "multi_replace_file_content",
              "apply_patch", "create_file", "delete_file", "edit", "write"}
READ_TOOLS = {"read_file", "view_file", "read", "list_dir", "glob", "grep_search", "find_by_name"}
COMMAND_TOOLS = {"run_command", "exec_command", "bash", "shell"}
PATH_KEYS = {"path", "paths", "filepath", "filepaths", "file", "files", "targetfile", "targetfilepath",
             "targetdirectory", "directory", "absolutepath", "absolutefspath", "searchpath", "searchpaths"}
_PLUGIN_PARTS = PurePosixPath(policy.BBX_INSTALLED_PLUGIN).parts[1:]
_PRIVATE_PARTS = (policy.WORKER_DENIED_PATH_PARTS - {_PLUGIN_PARTS[-1]}) | {"triage.env"}
_PRIVATE_PATTERNS = tuple(PurePosixPath(path).parts[1:] for path in (
    *policy.WORKER_SANDBOX_EXTRA_DENY, policy.BBX_LOG_ROOT, policy.BBX_CONFIG_ROOT, policy.BBX_INSTALLED_PLUGIN,
))
_SHA = r"[0-9a-fA-F]{7,64}"
SHA_RE = re.compile(r"(?<![\w])" + _SHA + r"(?![\w])")
SHELLS = {"sh", "bash", "zsh"}
_HOST_PROGRAMS = policy.WORKER_DENIED_PROGRAMS | policy.COORDINATOR_ONLY_SINGLE | {"reboot", "shutdown", "systemctl"}


def full_oid(value):
    if isinstance(value, str):
        oid = value.lower()
        if git_fence.HEX40_RE.fullmatch(oid):
            return oid
    return None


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
    if bbx := shell_guard.extract_script_command(shlex.join(words), {"bbx.py"}):
        return bbx[0], bbx[1:]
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


def _contains_parts(parts, pattern):
    return any(parts[index:index + len(pattern)] == pattern for index in range(len(parts)))


def installed_plugin(path):
    parts = PurePosixPath(path).parts
    return any(_contains_parts(parts, (*_PLUGIN_PARTS, folder))
               for folder in ("schemas", "runtime", "scripts", "guards"))


def sensitive_path(path):
    for form in (path, posixpath.normpath(path)):
        parts = PurePosixPath(form).parts
        if _PRIVATE_PARTS.intersection(parts) or any(_contains_parts(parts, pattern) for pattern in _PRIVATE_PATTERNS):
            return True
    return False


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
        program in _HOST_PROGRAMS
        or program == "git" and args[:1] == ["push"]
        or bool(args) and (program, args[0]) in policy.COORDINATOR_ONLY_SUBCMDS
        or program == "bbx.py" and bool(args) and (
            args[0] in policy.BBX_ASK_SUBCMDS or args[0] == "gc" and "--apply" in args[1:]
        )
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


class CapturedApprovalPolicy(pool_approval.ApprovalPolicy):
    """Apply the pool guard with the producer's roots and no auditor-local configuration."""

    def __init__(self, cwd, repo, readonly, facts):
        super().__init__("/", cwd, repo, readonly)
        home = facts.get("home")
        self.home = home if isinstance(home, str) and home.startswith("/") else "/"
        roots = facts.get("deny_roots")
        self.complete = (facts.get("complete") is not False and isinstance(roots, list)
                         and all(isinstance(root, str) and root.startswith("/") for root in roots))
        self.roots = roots if self.complete else ()

    def _deny_roots(self, home):
        roots = {*self.roots, *policy.CREDENTIAL_ROOTS, *policy.WORKER_SANDBOX_EXTRA_DENY,
                 policy.BBX_CONFIG_ROOT, policy.BBX_LOG_ROOT}
        if self.repo and self.repo != self.cwd:
            roots.add(self.repo)
            # A macOS capture can be replayed on a host without these system symlinks.
            for prefix in ("/private/tmp/", "/private/var/"):
                if self.repo.startswith(prefix):
                    roots.add(self.repo.removeprefix("/private"))
        return {form for root in roots for form in shell_guard.path_forms(policy.home_path(root, home), self.cwd)}
