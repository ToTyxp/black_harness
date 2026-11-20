#!/usr/bin/env python3
"""Classify app-server approvals and track session compaction limits."""

from collections import deque
from itertools import groupby
import os
from pathlib import Path
import re
import shlex

from bbx_pool_home import lock_file, private_dir, read_json, write_json
from bbx_schema import UUID_RE

LEGACY = {"execCommandApproval", "applyPatchApproval"}
PERMISSIONS = "item/permissions/requestApproval"
APPROVAL_METHODS = LEGACY | {
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval", PERMISSIONS,
}
COMPACTION_FILE = "compaction-escalation.json"

RED_PROGRAMS = {"sudo", "launchctl", "security", "osascript", "bbx_ctl.py", "bbx_codex_pool.py"}
RED_COMMAND = re.compile(r'''(?:^|[\s/'";&|()])(?:sudo|launchctl|security|osascript)(?=$|[\s'";&|()])''')
ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*=")
COMMAND_SEPARATORS = frozenset(";&|()\n")


def within(path, root):
    return path == root or root in path.parents


def normalized(path, cwd):
    return (cwd / Path(path).expanduser()).resolve()


def shell_words(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


def _wrapper_options(argv, wrapper):
    unknown_cwd = False
    while argv and argv[0].startswith("-"):
        option = argv.popleft()
        if option == "--":
            break
        if wrapper == "env":
            short = option[1:].lstrip("i") if not option.startswith("--") else ""
            if short.startswith("C") or option == "--chdir" or option.startswith("--chdir="):
                unknown_cwd = True
            if short in ("u", "C") or option in ("--unset", "--chdir"):
                if argv:
                    argv.popleft()
        elif wrapper == "command" and ("v" in option or "V" in option):
            # Query options describe commands without executing them.
            argv.clear()
        elif wrapper == "exec" and re.fullmatch(r"-[cl]*a", option) and argv:
            argv.popleft()
    return unknown_cwd


def _shell_script(argv):
    options = iter(argv)
    inline = False
    for option in options:
        if option == "--":
            return next(options, None) if inline else None
        if option in ("-", "+") or not option.startswith(("-", "+")):
            return option if inline else None
        if option.startswith("--"):
            if option in ("--rcfile", "--init-file"):
                next(options, None)
            continue
        flags = option[1:]
        if option.startswith("-") and "c" in flags:
            inline = True
        if "o" in flags or "O" in flags:
            next(options, None)
    return None


def invocations(words, inherited_unknown_cwd=False):
    for separator, group in groupby(words, lambda word: bool(word) and set(word) <= COMMAND_SEPARATORS):
        if separator:
            continue
        argv = deque(group)
        unknown_cwd = inherited_unknown_cwd
        while argv:
            name = Path(argv[0]).name
            if name in ("env", "command", "exec"):
                argv.popleft()
                unknown_cwd = _wrapper_options(argv, name) or unknown_cwd
            elif ASSIGNMENT.match(argv[0]) or name in {
                "nohup", "time", "if", "then", "elif", "else", "while", "until", "do", "!",
            }:
                argv.popleft()
            else:
                break
        if not argv:
            continue
        if Path(argv[0]).name in {"sh", "bash", "zsh"}:
            argv.popleft()
            if script := _shell_script(argv):
                yield from invocations(shell_words(script), unknown_cwd)
        else:
            yield list(argv), unknown_cwd


def unsafe_rm(args, locations, root):
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif not (options and len(arg) > 1 and arg.startswith("-")):
            if arg.startswith("~") or "$" in arg or "`" in arg:
                return True
            for cwd in locations:
                if cwd is None and not Path(arg).is_absolute():
                    return True
                path = normalized(arg, cwd or root)
                if path == root or not within(path, root):
                    return True
    return False


def approval_response(method, accept):
    if method in LEGACY:
        return {"decision": "approved" if accept else {"denied": {"rejection": "BBX approval policy"}}}
    return {"decision": "accept" if accept else "decline"}


def operation(method, params, cwd):
    command = params.get("command")
    if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
        command = shlex.join(command)
    changes = params.get("fileChanges")
    paths = list(changes) if isinstance(changes, dict) else []
    if params.get("grantRoot"):
        paths.append(params["grantRoot"])
    return {
        "cwd": params.get("cwd") or str(cwd),
        "command": command if isinstance(command, str) else "",
        "paths": paths,
        "actions": params.get("commandActions"),
        "permissions": params.get("permissions" if method == PERMISSIONS else "additionalPermissions"),
    }


class ApprovalPolicy:
    def __init__(self, config, cwd, repo, readonly):
        self.config = config
        self.cwd = Path(cwd).resolve()
        self.repo = Path(repo).resolve() if repo else None
        self.readonly = readonly

    def classify(self, op):
        if self.readonly:
            return "red"
        settings = read_json(self.config / "approval_policy.json", {})
        if not isinstance(settings, dict):
            settings = {}
        home = Path.home()
        blocked = [self.config, *(home / path for path in (".ssh", ".aws", ".codex", ".gemini/antigravity"))]
        blocked.extend(self.config_paths(settings, "deny_roots"))
        if log_dir := os.environ.get("CODEX_BLACKBOX_LOG_DIR"):
            blocked.append(Path(log_dir).expanduser())
        if self.repo and self.repo != self.cwd:
            blocked.append(self.repo)
        blocked = [root.resolve() for root in blocked]
        sibling_root = home / ".gemini-codex-runs"

        def red_path(path):
            if any(part in {"auth.json", "codex-blackbox", ".ssh", ".aws", ".codex", ".git"} for part in path.parts):
                return True
            if any(within(path, root) for root in blocked):
                return True
            if within(path, sibling_root) and not within(path, self.cwd):
                return True
            if within(path, self.cwd.parent) and not within(path, self.cwd):
                parts = path.relative_to(self.cwd.parent).parts
                return bool(parts and parts[0].startswith("wt-"))
            return False

        command = op["command"]
        if RED_COMMAND.search(command):
            return "red"
        try:
            words = shell_words(command)
            cwd = normalized(op["cwd"], self.cwd)
            paths = list(op["paths"])
            for action in op["actions"] or ():
                if action.get("path"):
                    paths.append(action["path"])
            permissions = op["permissions"] or {}
            filesystem = permissions.get("fileSystem") or {}
            for entry in filesystem.get("entries") or ():
                path = entry.get("path", {}).get("path")
                if path:
                    paths.append(path)
            for key in ("read", "write"):
                paths.extend(filesystem.get(key) or ())

            expanded = list(words)
            locations = {cwd}
            for argv, unknown_cwd in invocations(words):
                program = Path(argv[0]).name
                if program == "cd" and not unknown_cwd:
                    destination = argv[1] if len(argv) == 2 else ""
                    if not destination or destination.startswith("-") or any(ch in destination for ch in "$`"):
                        locations.add(None)
                    elif Path(destination).is_absolute() or locations == {cwd}:
                        locations.add(normalized(destination, cwd))
                    else:
                        locations.add(None)
                elif program == "rm" and unsafe_rm(argv[1:], {None} if unknown_cwd else locations, self.cwd):
                    return "red"
                expanded.extend(argv)
            programs = [Path(word).name for word in expanded]
            if any(name in RED_PROGRAMS for name in programs) or ("git" in programs and "push" in programs):
                return "red"
            paths.extend(word.split("=", 1)[-1] for word in expanded if "://" not in word)
            if red_path(cwd) or any(red_path(cwd / Path(path)) or red_path(normalized(path, cwd)) for path in paths):
                return "red"
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return "red"
        return "green"

    @staticmethod
    def config_paths(settings, key):
        entries = settings.get(key)
        if not isinstance(entries, list):
            return []
        return [Path(entry).expanduser() for entry in entries if isinstance(entry, str)
                and Path(entry).expanduser().is_absolute()]


def task_tmp(cwd):
    directory = Path(cwd) / ".task-tmp"
    return private_dir(directory)


class SessionState:
    def __init__(self, config, session_id, cwd):
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid Codex session ID")
        self.directory = private_dir(config / "pool-sessions")
        self.path = self.directory / f"{session_id.lower()}.json"
        self.cwd = str(Path(cwd).resolve())
        self.session_id = session_id
        self.data = read_json(self.path, {})
        if self.data and self.data.get("cwd") != self.cwd:
            raise ValueError("Codex session belongs to a different workspace")
        self.data.setdefault("cwd", self.cwd)

    def save(self):
        write_json(self.path, self.data)

    def begin(self, role, resume):
        with lock_file(self.path.with_suffix(".lock")):
            self.data.update(read_json(self.path, {}))
            family = "worker" if role in ("sol", "astra") else "reader"
            if self.data.get("family", family) != family:
                raise ValueError("Codex session belongs to a different role")
            self.data["family"] = family
            self.data.pop("pending", None)
            self.data.pop("grant", None)
            if resume and self.data.get("compaction_escalated"):
                if role == "sol":
                    self.data["allowed_compactions"] = self.data.get("allowed_compactions", 1) + 1
                self.data.pop("compaction_escalated")
                (task_tmp(self.cwd) / COMPACTION_FILE).unlink(missing_ok=True)
            self.save()
            return 0

    def compact(self, role):
        count = self.data.get("compaction_count", 0) + 1
        self.data["compaction_count"] = count
        allowed = self.data.get("allowed_compactions", 1)
        if role == "sol" and count > allowed:
            self.data["compaction_escalated"] = True
            self.save()
            write_json(task_tmp(self.cwd) / COMPACTION_FILE, {
                "session_id": self.session_id, "compaction_count": count, "allowed_compactions": allowed,
            })
            return 79
        self.save()
        return 0
