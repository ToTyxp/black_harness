"""Inspect visible shell words without evaluating shell or interpreter code."""

import os
from pathlib import Path
import re
import shlex
import shutil

from .policy import (
    BBX_ASK_SUBCMDS, BBX_AUTO_ALLOW_SUBCMDS, BBX_READ_ONLY_SUBCMDS, COORDINATOR_ONLY_SINGLE,
    COORDINATOR_ONLY_SUBCMDS, CREDENTIAL_BASENAMES, HOST_COMMANDS, home_path, trusted_bbx_scripts,
)

# Complete quotes are atomic. A stray quote does not hide later separators.
_TOKEN = re.compile(
    r"(?P<comment>(?<![^\s;&|()\n])#[^\n]*)"
    r"|(?P<redirect>&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))"
    r"|(?P<boundary>&&|\|\||[;&|()\n])"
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
_BBX_FILE_OPTIONS = {"--prompt", "--out", "--slices-file"}
_BBX_PATH_OPTIONS = {"--repo", "--wt"} | _BBX_FILE_OPTIONS
_BBX_OPTION_ALIASES = {"--repo-dir": "--repo", "--wt-dir": "--wt", "--worktree": "--wt"}
_BBX_VALUE_OPTIONS = _BBX_PATH_OPTIONS | _BBX_OPTION_ALIASES.keys() | {
    "--note", "--findings", "--reason", "--backend", "--tier", "--mode", "--model", "--effort",
    "--session", "--expect-round", "--branch", "--goal", "--run-id", "--slices", "--patch",
}
_BBX_PLAN_FLAGS = {"--plan", "--plan-audit"}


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


def _literal_words(source, home):
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", source):
        return []
    words = []
    for token in _TOKEN.finditer(source):
        raw = token[0]
        if token.lastgroup != "word" or re.search(r"[$`\\]", raw):
            return []
        # Preserve double-quoted fragments so embedded apostrophes cannot mask shell metacharacters.
        outside_single_quotes = re.sub(r"('[^']*')|\"[^\"]*\"", lambda m: "" if m[1] else m[0], raw)
        if re.search(r"[*?\[\]{}]", outside_single_quotes):
            return []
        value = _word(raw)
        words.append(home_path(value, home) if raw.startswith("~/") else value)
    return words


def _trusted_bbx_argv(source, cwd, home):
    words = _literal_words(source, home)
    if not words:
        return []
    program = Path(words[0])
    if _PYTHON.fullmatch(program.name):
        if "/" in words[0] and os.path.realpath(os.path.join(cwd, words[0])) not in {
            os.path.realpath(path) for path in ("/usr/bin/python3", shutil.which(program.name) or "/usr/bin/python3")
        }:
            return []
        words = words[1:]
        while words and re.fullmatch(r"-[BEISs]+", words[0]):
            words = words[1:]
        if words[:1] == ["--"]:
            words = words[1:]
    elif "/" not in words[0]:
        return []
    if not words or not words[0] or words[0].startswith("-"):
        return []
    try:
        script = Path(cwd, words[0]).resolve(strict=True)
    except (OSError, RuntimeError):
        return []
    if script.is_file() and script in trusted_bbx_scripts(home):
        return ["bbx.py", *words[1:]]
    return []


def _gc_applies(args):
    return any(len(option) > 2 and "--apply".startswith(option)
               for word in args for option in [word.partition("=")[0]])


def is_trusted_coordinator_bbx_command(source: str, cwd: str, *, home=None) -> bool:
    argv = _trusted_bbx_argv(source, cwd, Path.home() if home is None else home)
    return len(argv) > 1 and argv[1] in BBX_AUTO_ALLOW_SUBCMDS and (
        argv[1] != "gc" or not _gc_applies(argv[2:])
    )


def bbx_command_operands(args, *, allow_abbreviations=False):
    """Read BBX long options and leave only positional operands."""
    selected = {}
    positionals = []
    tokens = iter(args)
    for arg in tokens:
        option, equal, value = arg.partition("=")
        if arg == "--":
            positionals.extend(tokens)
            break
        if not option.startswith("--"):
            if not option.startswith("-"):
                positionals.append(arg)
            continue
        if option in _BBX_PLAN_FLAGS and not equal:
            selected[option] = True
            continue
        slot = _BBX_OPTION_ALIASES.get(option, option) if option in _BBX_VALUE_OPTIONS else None
        if slot is None and allow_abbreviations:
            matches = {_BBX_OPTION_ALIASES.get(flag, flag) for flag in _BBX_VALUE_OPTIONS if flag.startswith(option)}
            if len(matches) > 1:
                return None, []
            slot = next(iter(matches), None)
        if slot is None:
            continue
        value = value if equal else next(tokens, None)
        if value is None or (not equal and value.startswith("--")):
            return None, []
        if slot in _BBX_PATH_OPTIONS and (slot in selected or not value or value.startswith("-")):
            return None, []
        selected[slot] = value
    return selected, positionals


def _has_bbx_operand(source, cwd, home):
    visible = re.search(r"(?<![\w.])bbx\.py(?![\w.])", source)
    if visible and not _literal_words(source, home):
        return True
    for argv, operands in split_flat_commands(source):
        if any(os.path.basename(os.path.join(cwd, word)) == "bbx.py"
               or os.path.basename(os.path.realpath(os.path.join(cwd, word))) == "bbx.py"
               for word in argv[:1]):
            return True
        # Compound forms and interpreters with inline commands are ineligible for locked execution.
        if visible and operands and (
            not argv or os.path.basename(argv[0]) in _SHELLS | _WRAPPERS | {"!"}
            or _PYTHON.fullmatch(os.path.basename(argv[0]))
        ):
            return True
    return False


def locked_bbx_command_denial(source, cwd, lock, *, home=None):
    home = Path.home() if home is None else home
    argv = _trusted_bbx_argv(source, cwd, home)
    if not argv and not _has_bbx_operand(source, cwd, home):
        return ""
    if len(argv) < 2 or not lock or lock.get("role") not in {"worker", "reviewer", "squad_lead"}:
        return "BBX execution requires a trusted direct command and an authenticated role."
    subcommand, args = argv[1], argv[2:]
    if subcommand in BBX_ASK_SUBCMDS or (subcommand == "gc" and _gc_applies(args)):
        return "Batch initialization, spec changes, child merges and applied GC require the coordinator."
    if subcommand not in BBX_AUTO_ALLOW_SUBCMDS or (
        subcommand not in BBX_READ_ONLY_SUBCMDS and lock["role"] != "squad_lead"
    ):
        return "The locked role cannot execute this BBX subcommand."
    repo, wt = (lock.get(key) for key in ("repo", "wt"))
    if not repo or not wt or not all(os.path.isabs(path) and os.path.isdir(path) for path in (repo, wt)):
        return "BBX execution requires both repository and worktree in the lock."
    repo, wt, cwd = map(os.path.realpath, (repo, wt, cwd))
    if cwd not in {repo, wt}:
        return "BBX command cwd differs from the locked repository and worktree."
    selected, positionals = bbx_command_operands(args, allow_abbreviations=True)
    if selected is None:
        return "BBX command has ambiguous or missing option values."

    def resolve(path):
        return os.path.realpath(os.path.join(cwd, home_path(path, home)))

    supplied_repo = selected.get("--repo")
    if supplied_repo is None and subcommand != "probe":
        supplied_repo = positionals[0] if positionals else ""
    if (supplied_repo is not None and (not supplied_repo or resolve(supplied_repo) != repo)) or (
        "--wt" in selected and resolve(selected["--wt"]) != wt
    ):
        return "BBX repository or worktree argument differs from the lock."
    for option in _BBX_FILE_OPTIONS & selected.keys():
        path = resolve(selected[option])
        if not any(within(path, root) for root in (repo, wt)):
            return "BBX file argument leaves the locked repository and worktree."
    return ""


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
