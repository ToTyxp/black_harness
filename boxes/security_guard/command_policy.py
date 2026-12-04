"""Apply path, approval, and read-only rules to visible command execution."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re

from .bbx_command import BBX_NAMES, bbx_words
from .policy import ProtectedPaths, absolute, contained
from .shell_guard import (
    SHELL_EVAL, SHELLS, ShellCommand, git_invocation, path_candidates, split_commands, visible_execution,
)


ASK_BBX = frozenset({"update-spec", "merge-main"})
_RELEASE_SCRIPTS = frozenset({"publish-release.sh", "publish-plugin-release.sh"})
_HOST_PROGRAMS = frozenset({"sudo", "su", "launchctl", "security", "osascript"})
_REMOVAL = frozenset({"rm", "rmdir"})
_WRITE_COMMANDS = _REMOVAL | frozenset({
    "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "mktemp", "touch", "tee", "ln", "unlink", "dd", "truncate",
    "install", "patch", "ed", "ex",
})
_GIT_READ = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "cat-file"})
_GIT_SAFE_OPTIONS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks"})
_GIT_EXEC_OPTIONS = frozenset({"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"})
_RG_EXEC_OPTIONS = frozenset({"--pre", "--pre-glob", "--hostname-bin"})
_FIND_MUTATING_ACTIONS = frozenset({"-delete", "-fls", "-fprint", "-fprint0", "-fprintf", "-exec", "-execdir", "-ok", "-okdir"})
_IN_PLACE = {"sed": re.compile(r"-[Ealnrsu]*i"), "perl": re.compile(r"-[0-9aclnpsuw]*i")}
_CONTROL = frozenset({"&&", "||", "|", ";", "\n", ""})


@dataclass(frozen=True)
class CommandCheck:
    denied: str = ""
    confirm: bool = False
    ask: bool = False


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
    if boundary and not contained(raw, boundary) and (write or not paths.is_readonly_allowed(raw)):
        return "Command path is outside the locked checkout."
    return ""


def _git_cwd(
    options: tuple[str, ...], cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
) -> str:
    flags = iter(options)
    for option in flags:
        if option == "-C":
            value = next(flags, "")
            if value:
                cwd = absolute(value, cwd, paths.home)
                if reason := _path_denial(cwd, paths, boundary, worker):
                    raise ValueError(reason)
        elif option not in _GIT_SAFE_OPTIONS:
            if worker and readonly:
                raise ValueError("Git global option is outside the read-only policy.")
            if option in ("-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"):
                next(flags, None)
    return cwd


def _writes_files(program: str, args: tuple[str, ...], git_subcommand: str) -> bool:
    if program in _WRITE_COMMANDS:
        return True
    if program == "git":
        return git_subcommand not in _GIT_READ or _git_external_option(args)
    if program in _IN_PLACE:
        in_place = _IN_PLACE[program]
        return any(arg.partition("=")[0] == "--in-place" or in_place.match(arg) for arg in args)
    if program == "find":
        return _flag_present(args, _FIND_MUTATING_ACTIONS)
    if program == "sort":
        return any(arg.partition("=")[0] == "--output" or arg.startswith("-o") for arg in args)
    return False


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
    ask = bbx_subcommand in ASK_BBX
    confirmation = (
        program in _HOST_PROGRAMS | _RELEASE_SCRIPTS
        or bool(shell_argv and _program(shell_argv[0], command_cwd, paths) in _RELEASE_SCRIPTS)
        or git_subcommand == "push"
        or bbx_subcommand == "gc" and "--apply" in script[2:]
    )
    try:
        git_cwd = _git_cwd(git_options, command_cwd, paths, boundary, worker, readonly)
    except ValueError as exc:
        return CommandCheck(str(exc)), cwd
    if reason := _path_denial(cwd, paths, boundary, worker):
        return CommandCheck(reason), cwd
    writes = _writes_files(program, git_args if program == "git" else args, git_subcommand)
    for index, word in enumerate(segment.words):
        # Git's subcommand operands use its own working directory. Shell redirects use the shell cwd.
        base = git_cwd if git_subcommand and index >= len(segment.words) - len(git_args) else command_cwd
        if index < len(segment.words) - len(words):
            base = cwd
        for path in path_candidates(word, base, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=writes, patterns=True):
                return CommandCheck(reason), cwd
    for operator, word in segment.redirects:
        if readonly and (">" in operator or not word):
            return CommandCheck("Read-only approvals cannot redirect output."), cwd
        for path in path_candidates(word, cwd, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=">" in operator, patterns=True):
                return CommandCheck(reason), cwd
    nested_shell = program in SHELLS and len(args) == 2 and SHELL_EVAL.fullmatch(args[0]) and depth < 3
    if nested_shell:
        nested = inspect_shell(
            split_commands(args[1], paths.home), command_cwd, paths,
            boundary=boundary, worker=worker, readonly=readonly, depth=depth + 1,
        )
        if nested.denied:
            return nested, cwd
        confirmation |= nested.confirm
        ask |= nested.ask
    if worker:
        if confirmation or ask or bbx:
            return CommandCheck("This command requires the coordinator or a direct, bound BBX invocation."), cwd
        if program in _REMOVAL:
            root = boundary or paths.checkout
            operands = args[args.index("--") + 1:] if "--" in args else tuple(arg for arg in args if not arg.startswith("-"))
            for operand in operands:
                target = absolute(operand, command_cwd, paths.home)
                if not contained(target, root) or os.path.realpath(target) == os.path.realpath(root):
                    return CommandCheck("Removal must target a child of the checkout."), cwd
        if readonly and (
            not segment.literal
            or segment.separator not in _CONTROL
            or segment.assignments
            or "/" in (words[0] if words else "")
            or writes
            or program in SHELLS and not nested_shell
            or program in (".", "eval", "source")
            or program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
        ):
            return CommandCheck("Read-only approvals disallow write operations or unverifiable shell syntax."), cwd
    result = CommandCheck(confirm=confirmation, ask=ask and not confirmation)
    if program == "cd":
        operands = args[1:] if args[:1] == ("--",) else args
        if not segment.literal or len(operands) > 1 or (operands and operands[0].startswith("-")):
            if boundary or readonly:
                return CommandCheck("Working directory cannot be determined."), cwd
            return result, cwd
        cwd = absolute(operands[0] if operands else "~", command_cwd, paths.home)
        if reason := _path_denial(cwd, paths, boundary, worker):
            return CommandCheck(reason), cwd
    return result, cwd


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
    ask = False
    for segment in segments:
        destinations: set[str] = set()
        for location in locations:
            check, destination = _check_segment(segment, location, paths, boundary, worker, readonly, depth)
            if check.denied:
                return check
            confirm |= check.confirm
            ask |= check.ask
            destinations.add(destination)
        locations = destinations if direct_chain else locations | destinations
        if len(locations) > 32:
            return CommandCheck("Too many possible command working directories.")
    return CommandCheck(confirm=confirm, ask=ask and not confirm)
