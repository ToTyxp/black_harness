"""Apply path, approval, and read-only rules to visible command execution."""

from __future__ import annotations

from dataclasses import dataclass
import os

from .bbx_command import BBX_NAMES, bbx_words
from .policy import ProtectedPaths, absolute, contained
from .shell_guard import (
    PYTHON, SHELL_EVAL, SHELLS, WRAPPERS, ShellCommand, git_invocation, path_candidates, split_commands,
    visible_execution,
)


CONFIRM_BBX = frozenset({"batch-init", "update-spec", "merge-main"})
_RELEASE_SCRIPTS = frozenset({"publish-release.sh", "publish-plugin-release.sh"})
_HOST_PROGRAMS = frozenset({"sudo", "su", "launchctl", "security", "osascript"})
_READ_COMMANDS = frozenset({
    "cat", "echo", "grep", "head", "ls", "printf", "pwd", "rg", "stat", "tail", "true", "wc",
})
_GIT_READ = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "cat-file"})
_GIT_SAFE_OPTIONS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks"})
_GIT_EXEC_OPTIONS = frozenset({"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"})
_RG_EXEC_OPTIONS = frozenset({"--pre", "--pre-glob", "--hostname-bin"})
_CONTROL = frozenset({"&&", "||", "|", ";", "\n", ""})
_OPAQUE_PROGRAMS = frozenset({"eval", "source", ".", "xargs", "ruby", "perl", "node", "nodejs"})
_REMOVAL = frozenset({"rm", "rmdir"})
_WRITES_ANCESTORS = _REMOVAL | {"mv", "cp", "chmod", "chown"}


@dataclass(frozen=True)
class CommandCheck:
    denied: str = ""
    confirm: bool = False


def _flag_present(args: tuple[str, ...], flags: frozenset[str]) -> bool:
    return any(arg.partition("=")[0] in flags for arg in args)


def _git_external_option(args: tuple[str, ...]) -> bool:
    return any(
        flag.startswith("--") and len(flag) > 2 and any(option.startswith(flag) for option in _GIT_EXEC_OPTIONS)
        for arg in args
        for flag in (arg.partition("=")[0],)
    )


def _program(word: str, cwd: str, paths: ProtectedPaths) -> str:
    return os.path.basename(os.path.expandvars(word)) if "/" not in word else os.path.basename(
        os.path.realpath(absolute(word, cwd, paths.home))
    )


def _path_denial(
    raw: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    *,
    write: bool = False,
    patterns: bool = False,
) -> str:
    if paths.touches(raw, include_ancestors=write, git_admin=worker, patterns=patterns):
        return "Command touches a protected path."
    if boundary and not contained(raw, boundary):
        return "Command path is outside the locked checkout."
    return ""


def _git_cwd(options: tuple[str, ...], cwd: str, paths: ProtectedPaths, boundary: str, worker: bool) -> str:
    flags = iter(options)
    for option in flags:
        if option == "-C":
            value = next(flags, "")
            if value:
                cwd = absolute(value, cwd, paths.home)
                if reason := _path_denial(cwd, paths, boundary, worker):
                    raise ValueError(reason)
        elif option not in _GIT_SAFE_OPTIONS:
            if worker:
                raise ValueError("Git global option is outside the worker policy.")
            if option in ("-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"):
                next(flags, None)
    return cwd


def _file_inspection(program: str, args: tuple[str, ...], git_subcommand: str) -> bool:
    if program == "git":
        return git_subcommand in _GIT_READ and not _git_external_option(args)
    if program == "rg":
        return not _flag_present(args, _RG_EXEC_OPTIONS)
    return program in _READ_COMMANDS


def _worker_opaque(program: str, args: tuple[str, ...]) -> bool:
    if program in _OPAQUE_PROGRAMS or program in WRAPPERS:
        return True
    if program in SHELLS:
        return not args or any(arg.startswith("-") and "c" in arg[1:] for arg in args)
    if PYTHON.fullmatch(program):
        # A module or inline program has no inspectable file operand.
        operands = tuple(arg for arg in args if arg not in ("-B", "-E", "-I", "-S", "-s", "--"))
        return (
            not operands
            or operands[0].startswith("-") and operands[:2] != ("-m", "unittest")
        )
    return program == "find" and _flag_present(args, frozenset({"-exec", "-execdir", "-ok", "-okdir"}))


def _check_segment(
    segment: ShellCommand,
    cwd: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    readonly: bool,
    depth: int,
) -> tuple[CommandCheck, str]:
    words, directories = visible_execution(segment)
    command_cwd = cwd
    for directory in directories:
        command_cwd = absolute(os.path.expandvars(directory), command_cwd, paths.home)
        if reason := _path_denial(command_cwd, paths, boundary, worker):
            return CommandCheck(reason), cwd
    program = _program(words[0], command_cwd, paths) if words else ""
    args = words[1:]
    git_subcommand, git_args, git_options = git_invocation(args) if program == "git" else ("", (), ())
    shell_argv = tuple(arg for arg in args if not arg.startswith("-")) if program in SHELLS else ()
    script, _ = bbx_words(shell_argv or words)
    bbx = bool(script) and (
        os.path.basename(script[0]) in BBX_NAMES or _program(script[0], command_cwd, paths) in BBX_NAMES
    )
    bbx_subcommand = script[1] if bbx and len(script) > 1 else ""
    confirmation = (
        program in _HOST_PROGRAMS | _RELEASE_SCRIPTS
        or bool(shell_argv and _program(shell_argv[0], command_cwd, paths) in _RELEASE_SCRIPTS)
        or git_subcommand == "push"
        or bbx_subcommand in CONFIRM_BBX
        or bbx_subcommand == "gc" and "--apply" in script[2:]
    )
    try:
        git_cwd = _git_cwd(git_options, command_cwd, paths, boundary, worker)
    except ValueError as exc:
        return CommandCheck(str(exc)), cwd
    if reason := _path_denial(cwd, paths, boundary, worker):
        return CommandCheck(reason), cwd
    for index, word in enumerate(segment.words):
        # Git's subcommand operands use its own working directory. Shell redirects use the shell cwd.
        base = git_cwd if git_subcommand and index >= len(segment.words) - len(git_args) else command_cwd
        if index < len(segment.words) - len(words):
            base = cwd
        for path in path_candidates(word, base, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=program in _WRITES_ANCESTORS, patterns=True):
                return CommandCheck(reason), cwd
    for operator, word in segment.redirects:
        if worker and (operator.lstrip("0123456789") not in ("<", ">", ">>", ">|", "&>", "&>>") or not word):
            return CommandCheck("Unsupported shell redirect."), cwd
        for path in path_candidates(word, cwd, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=">" in operator, patterns=True):
                return CommandCheck(reason), cwd
    if program in SHELLS and len(args) == 2 and SHELL_EVAL.fullmatch(args[0]) and depth < 3 and not worker:
        nested = inspect_shell(split_commands(args[1], paths.home), command_cwd, paths, depth=depth + 1)
        if nested.denied:
            return nested, cwd
        confirmation |= nested.confirm
    if worker:
        raw_program = os.path.basename(segment.words[0]) if segment.words else ""
        if confirmation or bbx:
            return CommandCheck("This command requires the coordinator or a direct, bound BBX invocation."), cwd
        if not segment.literal or segment.separator not in _CONTROL or segment.assignments or raw_program in WRAPPERS:
            return CommandCheck("Worker commands must have visible, literal execution paths."), cwd
        if _worker_opaque(program, args):
            return CommandCheck("Worker command execution is opaque."), cwd
        if program == "git" and (_git_external_option(git_args) or git_subcommand in {"worktree", "clone"}):
            return CommandCheck("Git operation is outside the worker policy."), cwd
        if program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS):
            return CommandCheck("Command requests an external search program."), cwd
        if program in _REMOVAL:
            root = boundary or paths.checkout
            operands = args[args.index("--") + 1:] if "--" in args else tuple(arg for arg in args if not arg.startswith("-"))
            for operand in operands:
                target = absolute(operand, command_cwd, paths.home)
                if not contained(target, root) or os.path.realpath(target) == os.path.realpath(root):
                    return CommandCheck("Removal must target a child of the checkout."), cwd
        if readonly and (
            any(">" in operator for operator, _ in segment.redirects)
            or "/" in (words[0] if words else "")
            or program not in ("", "cd") and not _file_inspection(program, git_args if program == "git" else args, git_subcommand)
        ):
            return CommandCheck("Read-only approvals require a known read operation."), cwd
    if program == "cd":
        operands = args[1:] if args[:1] == ("--",) else args
        if not segment.literal or len(operands) > 1 or (operands and operands[0].startswith("-")):
            if worker:
                return CommandCheck("Working directory cannot be determined."), cwd
            return CommandCheck(confirm=confirmation), cwd
        cwd = absolute(operands[0] if operands else "~", command_cwd, paths.home)
        if reason := _path_denial(cwd, paths, boundary, worker):
            return CommandCheck(reason), cwd
    return CommandCheck(confirm=confirmation), cwd


def inspect_shell(
    segments: list[ShellCommand],
    cwd: str,
    paths: ProtectedPaths,
    *,
    boundary: str = "",
    worker: bool = False,
    readonly: bool = False,
    depth: int = 0,
) -> CommandCheck:
    """Check each possible working directory after a conditional or indirect cd."""
    locations = {cwd}
    direct_chain = all(segment.separator in ("&&", "") for segment in segments)
    confirm = False
    for segment in segments:
        destinations: set[str] = set()
        for location in locations:
            check, destination = _check_segment(segment, location, paths, boundary, worker, readonly, depth)
            if check.denied:
                return check
            confirm |= check.confirm
            destinations.add(destination)
        locations = destinations if direct_chain else locations | destinations
        if len(locations) > 32:
            return CommandCheck("Too many possible command working directories.")
    return CommandCheck(confirm=confirm)
