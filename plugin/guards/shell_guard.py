"""Inspect visible shell words without evaluating shell or interpreter code."""

import os
import re
import shlex

from .policy import (
    COORDINATOR_ONLY_SINGLE, COORDINATOR_ONLY_SUBCMDS, CREDENTIAL_BASENAMES, HOST_COMMANDS, home_path,
)

# Complete quotes are atomic. A stray quote does not hide later separators.
_TOKEN = re.compile(
    r"(?P<comment>(?<![^\s;&|()\n])#[^\n]*)"
    r"|(?P<redirect>&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))"
    r"|(?P<boundary>&&|\|\||[;|\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\x60[^\x60]*\x60|\\[\s\S]|[^\s;|&<>()'"\x60\\])+)"""
    r"""|(?P<other>[&()'"\x60\\])"""
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_SHELLS = {"sh", "bash", "zsh"}
_WRAPPERS = {"env", "command", "exec", "time", "nohup"}
_GIT_VALUE_OPTIONS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
}


def expand_path(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def path_forms(path: str, cwd: str) -> set[str]:
    raw = os.path.join(cwd, path)
    return {os.path.abspath(raw), os.path.realpath(raw)}


def sensitive_path_forms(path: str, cwd: str) -> set[str]:
    """Include directories traversed before a parent component in the check."""
    forms = path_forms(path, cwd)
    parts = os.path.join(cwd, path).split(os.sep)
    for index, part in enumerate(parts):
        if part == "..":
            forms.add(os.path.realpath(os.sep.join(parts[:index]) or os.sep))
    return forms


def within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def sensitive_path(path: str, cwd: str, roots) -> bool:
    return any(
        os.path.basename(form) in CREDENTIAL_BASENAMES
        or any(within(form, root) for root in roots)
        for form in sensitive_path_forms(path, cwd)
    )


def _word(raw: str) -> str:
    try:
        return next(iter(shlex.split(raw.replace("\\\n", ""))), "")
    except ValueError:
        return raw


def _python_script(args: list[str]) -> list[str]:
    words = iter(args)
    for arg in words:
        if arg == "--":
            return list(words)
        if not arg.startswith("-"):
            return [arg, *words]
        if arg == "-":
            return []
        if arg == "--check-hash-based-pycs":
            next(words, None)
            continue
        if arg.startswith("--check-hash-based-pycs="):
            continue
        for index, flag in enumerate(arg[1:], start=2):
            if flag in "WX":
                if index == len(arg):
                    next(words, None)
                break
            if flag not in "BEIOSsuvq":
                return []
    return []


def _command_arguments(words: list[str]) -> list[str]:
    index = 0
    while index < len(words):
        word = words[index]
        program = os.path.basename(word)
        if _ASSIGNMENT.match(word):
            index += 1
            continue
        if program not in _WRAPPERS:
            break
        index += 1
        while index < len(words) and words[index].startswith("-"):
            option = words[index]
            index += 1
            if option == "--":
                break
            if program == "env":
                if option in ("-u", "--unset"):
                    index += 1
                elif option not in ("-i", "--ignore-environment") and not option.startswith("--unset="):
                    return []
            elif program == "command" and option in ("-v", "-V"):
                return []
            elif program == "exec" and re.fullmatch(r"-[cl]*a", option):
                index += 1
    args = words[index:]
    if not args:
        return []
    program = os.path.basename(args[0])
    if _PYTHON.fullmatch(program):
        script = _python_script(args[1:])
        return script if script[:1] != ["-"] else []
    if program in _SHELLS:
        index = 1
        while index < len(args) and re.fullmatch(r"-[eluvx]+", args[index]):
            index += 1
        script = args[index:]
        if script[:1] == ["--"]:
            return script[1:] if script[1:2] != ["-"] else []
        return script if script and not script[0].startswith("-") else []
    return args


def split_flat_commands(source: str):
    """Yield executable arguments and visible path operands for each flat segment."""
    words, operands = [], []
    redirected = False
    for token in _TOKEN.finditer(source):
        kind = token.lastgroup
        if kind == "boundary":
            yield _command_arguments(words), operands
            words, operands, redirected = [], [], False
        elif kind == "redirect":
            redirected = True
        elif kind in ("word", "other"):
            word = _word(token[0])
            if not redirected:
                words.append(word)
            if word:
                operands.append(word)
                if "=" in word:
                    operands.append(word.partition("=")[2])
            redirected = False
    yield _command_arguments(words), operands


def extract_script_command(cmd: str, script_names) -> list[str]:
    words = []
    for token in _TOKEN.finditer(cmd):
        if token.lastgroup == "comment":
            continue
        if token.lastgroup != "word" or "\x60" in token[0] or "$(" in token[0]:
            return []
        words.append(_word(token[0]))
    argv = _command_arguments(words)
    name = os.path.basename(argv[0]) if argv else ""
    return [name, *argv[1:]] if name in script_names else []


def git_subcommand(args: list[str]) -> str:
    options = iter(args)
    for arg in options:
        if arg in _GIT_VALUE_OPTIONS:
            next(options, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def _path_operands(args):
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif not (options and len(arg) > 1 and arg.startswith("-")):
            yield arg


def cd_destination(args, *, home=None):
    return next(_path_operands(args), os.fspath(home) if home is not None else os.path.expanduser("~"))


def host_removal(path: str, cwd: str, *, home=None) -> bool:
    home = os.path.expanduser("~") if home is None else os.fspath(home)
    roots = {"/", home, os.path.realpath(home), "/Users"}
    for form in path_forms(path, cwd):
        if form in roots:
            return True
        wildcard = re.search(r"[*?\[\{]", form)
        if wildcard and os.path.dirname(form[:wildcard.start()] + "_") in roots:
            return True
    return False


def unsafe_rm(args, cwd, root) -> bool:
    root = os.fspath(root)
    for arg in _path_operands(args):
        if arg.startswith("~") or "$" in arg or "\x60" in arg:
            return True
        if cwd is None and not os.path.isabs(arg):
            return True
        target = os.path.realpath(os.path.join(cwd or root, arg))
        if target == root or not within(target, root):
            return True
    return False


def host_command_denial(source, raw_cwd, protected, non_root, *, home=None) -> str:
    def expand(path):
        path = os.path.expandvars(path)
        return os.path.expanduser(path) if home is None else home_path(path, home)

    for argv, operands in split_flat_commands(source):
        if any(sensitive_path(expand(path), raw_cwd, protected) for path in operands if path):
            return "Command touches a protected path."
        if not argv:
            continue
        exe, *args = map(expand, argv)
        exe = os.path.basename(exe)
        if exe == "cd":
            destination = cd_destination(args, home=home)
            raw_cwd = os.path.join(raw_cwd, destination)
            if sensitive_path(raw_cwd, "", protected):
                return "Command enters a protected directory."
        if not non_root:
            continue
        if exe == "git" and git_subcommand(args) == "push":
            return "Remote git push requires the coordinator."
        if exe in HOST_COMMANDS or (
            exe == "rm" and any(host_removal(path, raw_cwd, home=home) for path in _path_operands(args))
        ):
            return "Host escalation or destructive removal requires the coordinator."
        first = next(_path_operands(args), "")
        if exe in COORDINATOR_ONLY_SINGLE or (exe, first) in COORDINATOR_ONLY_SUBCMDS:
            return "Release, ticket resolution or child merge requires the coordinator."
    return ""
