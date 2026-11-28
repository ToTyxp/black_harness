"""Inspect visible shell words without evaluating shell or interpreter code."""

from __future__ import annotations

from argparse import ArgumentError, ArgumentParser
import os
from pathlib import Path
import re
import shlex
import shutil

from .bbx_cli_spec import (
    BBX_FILE_OPTIONS, BBX_SUBCOMMANDS, build_bbx_parser, is_bbx_help_argv, parse_bbx_subcommand_args,
)
from .defaults import AUTOPILOT_CONFIRM_GIT_SUBCMDS, AUTOPILOT_CONFIRM_SCRIPTS, AUTOPILOT_CONFIRM_SUBCMDS
from .policy import (
    BBX_ASK_SUBCMDS, BBX_AUTO_ALLOW_SUBCMDS, BBX_READ_ONLY_SUBCMDS, COORDINATOR_ONLY_SINGLE,
    COORDINATOR_ONLY_SUBCMDS, CREDENTIAL_BASENAMES, HOST_COMMANDS, home_path, patrol_command_access,
    trusted_bbx_scripts,
)

# Complete quotes are atomic. A stray quote does not hide later separators.
_TOKEN = re.compile(
    r"(?P<comment>(?<![^\s;&|()\n])#[^\n]*)"
    r"|(?P<redirect>&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))"
    r"|(?P<boundary>&&|\|\||[;&|()\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\x60[^\x60]*\x60|\\[\s\S]|[^\s;|&<>()'"\x60\\])+)"""
    r"""|(?P<other>[&()'"\x60\\])"""
)
_LITERAL_ATOM = re.compile(r"""'([^']*)'|"([^"\\$`]*)"|([^\s;&|<>()'"$`\\*?\[\]{}#]+)""")
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_SHELLS = {"sh", "bash", "zsh"}
_WRAPPERS = {"env", "command", "exec", "time", "nohup"}
_GIT_VALUE_OPTIONS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
}
_GIT_INSPECTIONS = {"status", "diff", "log", "show"}
_LOCAL_GIT_SUBCOMMANDS = _GIT_INSPECTIONS | {
    "add", "annotate", "blame", "branch", "cat-file", "check-ignore", "checkout", "commit", "config", "describe",
    "for-each-ref", "grep", "init", "ls-files", "ls-tree", "merge", "merge-base", "mv", "rebase", "reflog",
    "restore", "rev-list", "rev-parse", "rm", "stash", "switch", "tag", "worktree",
}
_NODE_EVAL = re.compile(r"-[ip]*[ep]|--(?:eval|print)(?:=|$)")
_INLINE_EVAL = {
    "node": _NODE_EVAL, "nodejs": _NODE_EVAL,
    "perl": re.compile(r"-[A-Za-z]*[eE]"), "ruby": re.compile(r"-[A-Za-z]*e"),
}
_FILE_INSPECTIONS = {"cat", "head", "tail", "grep", "rg", "wc", "ls", "stat"}
_BBX_SCRIPT_NAME = re.compile(r"(?<![\w.])bbx\.py(?![\w.])")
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


def _command_arguments(words: list[str]) -> list[str] | None:
    """Return visible execution arguments, an empty list for no command, or None for opaque execution."""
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
                    return None
            elif program == "command" and option in ("-v", "-V"):
                return []
            elif program == "exec" and re.fullmatch(r"-[cl]*a", option):
                index += 1
    args = words[index:]
    if not args or not args[0]:
        return []
    program = os.path.basename(args[0])
    if _PYTHON.fullmatch(program):
        script = _python_script(args[1:])
        return script if script and script[0] != "-" else None
    if program in _SHELLS:
        index = 1
        while index < len(args) and re.fullmatch(r"-[eluvx]+", args[index]):
            index += 1
        script = args[index:]
        if script[:1] == ["--"]:
            return script[1:] if len(script) > 1 and script[1] != "-" else None
        return script if script and not script[0].startswith("-") else None
    return args


def _flat_command_operands(source: str):
    words, operands = [], []
    redirected = False
    for token in _TOKEN.finditer(source):
        kind = token.lastgroup
        if kind == "boundary":
            yield words, operands
            words, operands, redirected = [], [], False
        elif kind == "redirect":
            redirected = True
        elif kind in ("word", "other"):
            word = _word(token[0])
            if not redirected:
                words.append(word)
            if word:
                index = None if redirected else len(words) - 1
                operands.append((word, index, token[0]))
                if "=" in word:
                    operands.append((word.partition("=")[2], None, token[0]))
            redirected = False
    yield words, operands


def split_flat_commands(source: str):
    """Yield executable arguments and visible path operands for each flat segment."""
    for words, operands in _flat_command_operands(source):
        yield _command_arguments(words) or [], [word for word, _, _ in operands]


def split_approval_commands(source: str):
    """Yield command arguments and path operands, retaining None for opaque execution."""
    for words, operands in _flat_command_operands(source):
        # Preserve the supported test entry point with its default discovery arguments.
        if words in (["python3", "-m", "unittest"], ["python3", "-B", "-m", "unittest"]):
            argv = words
        else:
            argv = _command_arguments(words)
        yield argv, [word for word, _, _ in operands]


def has_direct_cd_chain(source: str) -> bool:
    """Check whether a flat && chain only changes cwd through direct cd commands."""
    if any(token[0] != "&&" for token in _TOKEN.finditer(source.strip())
           if token.lastgroup in {"boundary", "other"}):
        return False
    for words, _ in _flat_command_operands(source):
        argv = _command_arguments(words)
        if argv and os.path.basename(argv[0]) == "cd" and words[0] != "cd":
            return False
    return True


def extract_script_command(cmd: str, script_names) -> list[str]:
    words = _literal_words(cmd, Path.home())
    if not words:
        for token in _TOKEN.finditer(cmd):
            if token.lastgroup == "comment":
                continue
            if token.lastgroup != "word" or "\x60" in token[0] or "$(" in token[0]:
                return []
            words.append(_word(token[0]))
    argv = _command_arguments(words)
    name = os.path.basename(argv[0]) if argv else ""
    return [name, *argv[1:]] if name in script_names else []


def _strip_shell_line_continuations(source: str) -> str:
    """Erase unquoted or double-quoted shell backslash-newline continuations."""
    if "\\\n" not in source:
        return source
    out: list[str] = []
    quote: str | None = None
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = None
            index += 1
        elif char == "\\" and index + 1 < length:
            if source[index + 1] == "\n":
                index += 2
                continue
            out.append(source[index:index + 2])
            index += 2
        else:
            if quote is None and char in ("'", '"'):
                quote = char
            elif quote == '"' and char == '"':
                quote = None
            out.append(char)
            index += 1
    return "".join(out)


def _literal_words(source, home):
    source = _strip_shell_line_continuations(source)
    # Reject control characters other than '\n'. Unquoted '\n' still fails
    # because whitespace skipping only accepts space/tab and _LITERAL_ATOM
    # only allows '\n' inside complete single or double quotes.
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", source):
        return []
    words = []
    index = 0
    while index < len(source):
        if source[index] in " \t":
            index += 1
            continue
        start = index
        parts = []
        while index < len(source) and source[index] not in " \t":
            atom = _LITERAL_ATOM.match(source, index)
            if atom is None:
                return []
            parts.append(atom[atom.lastindex])
            index = atom.end()
        raw = source[start:index]
        tilde_path = raw.startswith("~/")
        if raw.startswith("=") or (raw.startswith("~") and not tilde_path):
            return []
        value = "".join(parts)
        words.append(home_path(value, home) if tilde_path else value)
    return words


def _trusted_bbx_invocation(source, cwd, home) -> tuple[list[str], list[str]]:
    words = _literal_words(source, home)
    if not words:
        return [], []
    entry_paths = []
    program = Path(words[0])
    if _PYTHON.fullmatch(program.name):
        if "/" in words[0] and os.path.realpath(os.path.join(cwd, words[0])) not in {
            os.path.realpath(path) for path in ("/usr/bin/python3", shutil.which(program.name) or "/usr/bin/python3")
        }:
            return [], []
        entry_paths.append(words[0])
        words = words[1:]
        while words and re.fullmatch(r"-[BEISs]+", words[0]):
            words = words[1:]
        if words[:1] == ["--"]:
            words = words[1:]
    elif "/" not in words[0]:
        return [], []
    if not words or not words[0] or words[0].startswith("-"):
        return [], []
    try:
        script = Path(cwd, words[0]).resolve(strict=True)
    except (OSError, RuntimeError):
        return [], []
    if script.is_file() and script in trusted_bbx_scripts(home):
        return ["bbx.py", *words[1:]], [*entry_paths, words[0]]
    return [], []


def _trusted_bbx_argv(source, cwd, home):
    return _trusted_bbx_invocation(source, cwd, home)[0]


def trusted_bbx_argv(source: str, cwd: str, *, home=None) -> list[str]:
    """Return canonical arguments for a trusted direct BBX invocation."""
    return _trusted_bbx_argv(source, cwd, Path.home() if home is None else home)


def _gc_applies(args):
    return any(len(option) > 2 and "--apply".startswith(option)
               for word in args for option in [word.partition("=")[0]])


def _parse_valid_bbx_subcommand(subcommand, args, *, require_all=True):
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return None, []
    selected, positionals = parse_bbx_subcommand_args(subcommand, args)
    required = int(spec.repo) + sum(is_required for _, is_required in spec.positionals)
    maximum = int(spec.repo) + len(spec.positionals)
    if selected is None or len(positionals) > maximum:
        return None, []
    if require_all and (
        len(positionals) < required or any(opt.required and opt.flag not in selected for opt in spec.options)
    ):
        return None, []
    return selected, positionals


def _patrol_access(subcommand, selected, positionals):
    if len(positionals) == 2 and positionals[0]:
        return patrol_command_access(subcommand, positionals[1], selected)
    return None


def is_trusted_coordinator_bbx_command(source: str, cwd: str, *, home=None) -> bool:
    argv = _trusted_bbx_argv(source, cwd, Path.home() if home is None else home)
    if is_bbx_help_argv(argv):
        return True
    if len(argv) > 1 and argv[1] == "patrol":
        selected, positionals = parse_bbx_subcommand_args("patrol", argv[2:])
        return _patrol_access("patrol", selected, positionals) in {"read", "coordinator"}
    return len(argv) > 1 and argv[1] in BBX_AUTO_ALLOW_SUBCMDS and (
        (argv[1] != "gc" or not _gc_applies(argv[2:]))
        and _parse_valid_bbx_subcommand(argv[1], argv[2:], require_all=False)[0] is not None
    )


def bbx_command_operands(args, *, allow_abbreviations=False, extra_value_options=(), option_aliases=None):
    """Parse recorded invocations whose caller may only have the argument tail."""
    value_options = {opt.flag for spec in BBX_SUBCOMMANDS.values() for opt in spec.options if opt.takes_value}
    value_options.update({"--model", *_BBX_PLAN_FLAGS, *extra_value_options})
    aliases = dict(option_aliases or {})
    tokens = list(args)
    for index, word in enumerate(tokens):
        if word == "--":
            break
        flag = word.partition("=")[0]
        if flag in _BBX_PLAN_FLAGS and word == flag:
            tokens[index] = flag + "="
        if allow_abbreviations and flag.startswith("--") and flag not in value_options and flag not in aliases:
            matches = {aliases.get(name, name) for name in value_options | aliases.keys() if name.startswith(flag)}
            if len(matches) > 1:
                return None, []
            if matches:
                aliases[flag] = matches.pop()
    selected, positionals = parse_bbx_subcommand_args(
        "probe", tokens, allow_unknown=True, extra_value_options=value_options, option_aliases=aliases,
    )
    if selected is not None:
        selected.update((flag, True) for flag in _BBX_PLAN_FLAGS & selected.keys() if selected[flag] == "")
    return selected, positionals


def _inspection_operand_start(words):
    """Find direct inspection arguments. Leave execution and output modes subject to the BBX guard."""
    if not words:
        return len(words)
    program = os.path.basename(words[0])
    if program == "git":
        subcommand = _git_subcommand_index(words[1:])
        if subcommand is None or words[subcommand + 1] not in _GIT_INSPECTIONS:
            return len(words)
        start, excluded = subcommand + 2, "--output"
    elif program in _FILE_INSPECTIONS:
        start, excluded = 1, "--pre" if program == "rg" else None
    else:
        return len(words)
    for arg in words[start:]:
        if arg == "--":
            break
        if arg.partition("=")[0] == excluded:
            return len(words)
    return start


def _has_bbx_operand(source, cwd, home):
    for words, operands in _flat_command_operands(source):
        inspection_start = _inspection_operand_start(words)
        for word, index, raw in operands:
            path = home_path(word, home)
            names_bbx = os.path.basename(path) == "bbx.py" or (
                os.path.basename(os.path.realpath(os.path.join(cwd, path))) == "bbx.py"
            )
            if not names_bbx and not _BBX_SCRIPT_NAME.search(word):
                continue
            if index is not None and index >= inspection_start and names_bbx and not (
                word.startswith("-") or re.search(r"[$\x60]", raw)
            ):
                continue
            return True
    return False


def locked_bbx_command_denial(source, cwd, lock, *, home=None, slice_matcher=None):
    if "\x00" in source:
        return "Command contains a NUL byte."
    home = Path.home() if home is None else home
    argv = _trusted_bbx_argv(source, cwd, home)
    if not argv and not _has_bbx_operand(source, cwd, home):
        return ""
    if len(argv) < 2 or not lock or lock.get("role") not in {"worker", "reviewer", "squad_lead"}:
        return "BBX execution requires a trusted direct command and an authenticated role."
    if is_bbx_help_argv(argv):
        return ""
    subcommand, args = argv[1], argv[2:]
    selected, positionals = parse_bbx_subcommand_args(subcommand, args)
    if (argv[0], subcommand) in COORDINATOR_ONLY_SUBCMDS or subcommand in BBX_ASK_SUBCMDS or (
        subcommand == "gc" and _gc_applies(args)
    ):
        return "This BBX subcommand requires the coordinator."
    if subcommand == "patrol":
        access = _patrol_access(subcommand, selected, positionals)
        if access == "confirmation":
            return "Patrol publish requires human confirmation in the coordinator session."
        if access != "read":
            return "Patrol mutations require the coordinator and valid action arguments."
    elif subcommand not in BBX_AUTO_ALLOW_SUBCMDS or (
        subcommand not in BBX_READ_ONLY_SUBCMDS and lock["role"] != "squad_lead"
    ):
        return "The locked role cannot execute this BBX subcommand."
    repo, wt = (lock.get(key) for key in ("repo", "wt"))
    if not repo or not wt or not os.path.isabs(repo) or not os.path.isabs(wt) or not os.path.isdir(repo):
        return "BBX execution requires an existing repository and an absolute worktree path in the lock."
    repo, wt, cwd = map(os.path.realpath, (repo, wt, cwd))
    spec = BBX_SUBCOMMANDS[subcommand]
    selected, positionals = _parse_valid_bbx_subcommand(subcommand, args)
    if selected is None:
        return "BBX command does not match the CLI arguments."
    if subcommand == "atlas" and lock["role"] != "squad_lead" and {"--out", "--refresh"} & selected.keys():
        return "Atlas output and refresh require the squad lead."

    def resolve(path):
        return os.path.realpath(os.path.join(cwd, home_path(path, home)))

    if spec.repo and (not positionals[0] or resolve(positionals[0]) != repo):
        return "BBX repository argument differs from the lock."
    if subcommand in {"run", "stage", "recast"}:
        matches = False
        if slice_matcher is not None and positionals[2] == lock.get("task"):
            try:
                matches = bool(slice_matcher(repo, positionals[1], positionals[2], wt))
            except Exception:
                pass
        if not matches:
            return "BBX run and slice do not match the locked worktree."
    allowed_roots = (repo, wt) if os.path.isdir(wt) else (repo,)
    for option in BBX_FILE_OPTIONS & selected.keys():
        path = resolve(selected[option])
        if not any(within(path, root) for root in allowed_roots):
            return "BBX file argument leaves the locked repository and worktree."
    return ""


def _git_subcommand_index(args):
    options = iter(enumerate(args))
    for index, arg in options:
        if arg in _GIT_VALUE_OPTIONS:
            next(options, None)
        elif not arg.startswith("-"):
            return index
    return None


def git_subcommand(args: list[str]) -> str:
    index = _git_subcommand_index(args)
    return args[index] if index is not None else ""


def _path_operands(args):
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif not (options and len(arg) > 1 and arg.startswith("-")):
            yield arg


def cd_destination(args, *, home=None):
    return next(_path_operands(args), os.fspath(home) if home is not None else os.path.expanduser("~"))


def has_command_substitution(source: str) -> bool:
    return "$(" in source or "`" in source


def dynamic_cd_target(target: str) -> bool:
    return target in ("", "-") or bool(re.search(r"[$`*?\[\]{}]", target))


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
    if "\x00" in source:
        return "Command contains a NUL byte."
    resolved_home = Path.home() if home is None else home
    trusted_argv, entry_paths = _trusted_bbx_invocation(source, raw_cwd, resolved_home)
    if is_bbx_help_argv(trusted_argv):
        if any(sensitive_path(home_path(path, resolved_home), raw_cwd, protected) for path in entry_paths):
            return "Command touches a protected path."
        return ""
    if len(trusted_argv) > 1:
        script, subcommand, *args = trusted_argv
        selected, positionals = parse_bbx_subcommand_args(subcommand, args)
        if selected is not None:
            paths = entry_paths + [selected[opt] for opt in BBX_FILE_OPTIONS & selected.keys()]
            if BBX_SUBCOMMANDS[subcommand].repo and positionals:
                paths.append(positionals[0])
            if any(sensitive_path(home_path(path, resolved_home), raw_cwd, protected) for path in paths):
                return "Command touches a protected path."
            if non_root and (script, subcommand) in COORDINATOR_ONLY_SUBCMDS:
                return "Release, ticket resolution, batch landing and child merge require the coordinator."
            return ""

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
            return "Release, ticket resolution, batch landing and child merge require the coordinator."
    return ""


class _GuardArgumentParser(ArgumentParser):
    def error(self, message):
        raise ArgumentError(None, message)


def _autopilot_bbx_requires_confirmation(source, cwd, home):
    argv = _trusted_bbx_argv(source, cwd, home)
    if is_bbx_help_argv(argv):
        return False
    if len(argv) < 2:
        return True
    subcommand, args = argv[1], argv[2:]
    selected, positionals = parse_bbx_subcommand_args(subcommand, args)
    if (
        subcommand in AUTOPILOT_CONFIRM_SUBCMDS
        or (subcommand == "gc" and _gc_applies(args))
        or selected is None
        or (subcommand == "patrol" and _patrol_access(subcommand, selected, positionals) not in {"read", "coordinator"})
    ):
        return True
    # Let the CLI parser enforce argument counts, groups, and option value syntax.
    parser = build_bbx_parser(_GuardArgumentParser, dict.fromkeys(BBX_SUBCOMMANDS), description="BBX")
    try:
        parser.parse_args(argv[1:])
    except (ArgumentError, OSError, RuntimeError, ValueError):
        return True
    return False


def autopilot_command_policy(source: str, raw_cwd: str, *, home=None) -> tuple[str, bool]:
    """Require confirmation for opaque operations and keep host escalations denied."""
    home = Path.home() if home is None else home

    def expand(path):
        return home_path(os.path.expandvars(path), home)

    if _has_bbx_operand(source, raw_cwd, home):
        if not _autopilot_bbx_requires_confirmation(source, raw_cwd, home):
            return "", False
        confirm = True
    else:
        confirm = not source.strip() or has_command_substitution(source)
    for argv, operands in split_flat_commands(source):
        words = [expand(word) for word in operands]
        names = {os.path.basename(word) for word in words}
        if names & (AUTOPILOT_CONFIRM_SCRIPTS | AUTOPILOT_CONFIRM_SUBCMDS) or ("gc" in words and _gc_applies(words)):
            confirm = True
        if not argv:
            confirm = True
            continue
        program, *args = map(expand, argv)
        program = os.path.basename(program)
        if program in HOST_COMMANDS or (
            program == "rm" and any(host_removal(path, raw_cwd, home=home) for path in _path_operands(args))
        ):
            return "Host escalation or destructive removal requires manual execution.", False
        git_cmd = git_subcommand(argv[1:]) if program == "git" else None
        if "$" in argv[0] or (git_cmd is not None and (
            git_cmd in AUTOPILOT_CONFIRM_GIT_SUBCMDS or git_cmd not in _LOCAL_GIT_SUBCOMMANDS
        )):
            confirm = True
        inline_eval = _INLINE_EVAL.get(program)
        if inline_eval and any(inline_eval.match(arg) for arg in argv[1:]):
            confirm = True
        if program == "cd":
            confirm |= dynamic_cd_target(cd_destination(argv[1:], home=home))
            raw_cwd = os.path.join(raw_cwd, cd_destination(args, home=home))
    return "", confirm
