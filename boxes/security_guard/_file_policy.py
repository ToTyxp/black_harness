"""Check file operands, transfers and redirections against checkout boundaries."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os
import re
from typing import Literal

from ._segment import ParsedSegment
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, BranchWriteScope, ProtectedPaths, absolute, contained, touches_named_slice,
)
from .shell_guard import ShellCommand, path_candidates


_REMOVAL = frozenset({"rm", "rmdir"})
_WRITE_COMMANDS = _REMOVAL | frozenset({
    "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "mktemp", "touch", "tee", "ln", "unlink", "dd", "truncate",
    "install", "patch", "ed", "ex",
})
_SLICE_READONLY_PROGRAMS = frozenset({
    "ls", "cat", "head", "tail", "wc", "stat", "file", "find", "rg", "grep", "pwd", "echo", "printf",
    "realpath", "readlink", "test", "[", "true", "false",
})
_RG_EXEC_OPTIONS = frozenset({"--pre", "--pre-glob", "--hostname-bin"})
_FIND_MUTATING_ACTIONS = frozenset({"-delete", "-fls", "-fprint", "-fprint0", "-fprintf", "-exec", "-execdir", "-ok", "-okdir"})
_IN_PLACE = {"sed": re.compile(r"-[Ealnrsu]*i"), "perl": re.compile(r"-[0-9aclnpsuw]*i")}
_CONTROL = frozenset({"&&", "||", "|", ";", "\n", ""})
BranchLeadMode = Literal["", "repo_readonly", "child_wt"]
_CHILD_WRITE_FLAGS = {
    "cp": frozenset({"-R", "-r", "-f", "-i", "-n", "-p", "-v", "--recursive"}),
    "mv": frozenset({"-f", "-i", "-n", "-v"}),
    "rm": frozenset({"-r", "-R", "-f", "-i", "-v", "--recursive", "--force"}),
    "rmdir": frozenset({"-v"}),
    "mkdir": frozenset({"-p", "-v", "--parents"}),
    "touch": frozenset({"-a", "-c", "-m", "--no-create"}),
    "tee": frozenset({"-a", "-i", "--append", "--ignore-interrupts"}),
    "unlink": frozenset(),
}
_BRANCH_GLOB_DENY = "Command writes to a path protected by the branch lock."
_OUTSIDE_ALLOW = "Command writes outside the delegated scope."


@dataclass(frozen=True)
class BranchCommand:
    boundary: str
    paths: ProtectedPaths
    mode: BranchLeadMode
    scope: BranchWriteScope
    base_ref: str
    writes: bool


def _flag_present(args: tuple[str, ...], flags: frozenset[str]) -> bool:
    return any(arg.partition("=")[0] in flags for arg in args)


def _path_denial(
    raw: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    *,
    write: bool = False,
    patterns: bool = False,
    require_contained: bool = False,
) -> str:
    if paths.touches(raw, include_ancestors=write, git_admin=worker, patterns=patterns):
        return "Command touches a protected path."
    if boundary and not contained(raw, boundary) and (write or require_contained or not paths.is_readonly_allowed(raw)):
        return "Command path is outside the locked checkout."
    return ""


def _transfer_operands(args: tuple[str, ...]) -> tuple[list[str], str]:
    operands = []
    target_dir = ""
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        if word.startswith("--"):
            option, attached, value = word.partition("=")
            if len(option) > 2 and "--target-directory".startswith(option):
                target_dir = value if attached else next(words, "")
            elif len(option) >= 4 and "--suffix".startswith(option) and not attached:
                next(words, None)
        elif word.startswith("-") and word != "-":
            for index, flag in enumerate(word[1:], start=2):
                if flag in "tS":
                    value = word[index:] or next(words, "")
                    if flag == "t":
                        target_dir = value
                    break
        else:
            operands.append(word)
    return operands, target_dir


def _copy_targets(args: tuple[str, ...], cwd: str, paths: ProtectedPaths) -> Iterator[str]:
    operands, target_dir = _transfer_operands(args)
    if not target_dir and len(operands) < 2:
        return
    target = target_dir or operands.pop()
    for destination in path_candidates(target, cwd, paths.home):
        yield destination
        if target_dir or os.path.isdir(destination):
            for source in operands:
                yield os.path.join(destination, os.path.basename(source.rstrip(os.sep)))


def _directory_mutation_operands(program: str, args: tuple[str, ...]) -> list[str]:
    if program == "mv":
        operands, target_dir = _transfer_operands(args)
        return operands if target_dir else operands[:-1]
    if program not in {"rm", "chmod", "chown", "chgrp"}:
        return []
    operands = []
    recursive = False
    has_reference = False
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        if word.startswith("--"):
            option, attached, _ = word.partition("=")
            recursive |= option == "--recursive"
            if option == "--reference" and program != "rm":
                has_reference = True
                if not attached:
                    next(words, None)
        elif word.startswith("-") and word != "-":
            recursive |= "R" in word or (program == "rm" and "r" in word)
            if program == "chmod" and re.fullmatch(r"-[rwxXstugo]+", word):
                operands.append(word)
        else:
            operands.append(word)
    if not recursive:
        return []
    return operands if program == "rm" or has_reference else operands[1:]


def _branch_write_denial(
    raw: str, boundary: str, paths: ProtectedPaths, scope: BranchWriteScope, *, subtree: bool = False,
) -> str:
    if reason := _path_denial(raw, paths, boundary, True, write=True):
        return reason
    if paths.touches_slice_worktree(raw) or touches_named_slice(raw):
        return SLICE_WORKTREE_WRITE_DENY
    if scope.outside_allow(raw, boundary):
        return _OUTSIDE_ALLOW
    if scope.blocked(raw, boundary, subtree=subtree):
        return _BRANCH_GLOB_DENY
    return ""


def _branch_write_targets(
    program: str, args: tuple[str, ...], cwd: str, boundary: str, paths: ProtectedPaths,
) -> Iterator[str]:
    operands = []
    literal = False
    for arg in args:
        if arg == "--" and not literal:
            literal = True
        elif not literal and arg.startswith("-") and arg != "-":
            flags = _CHILD_WRITE_FLAGS[program]
            if arg not in flags and (arg.startswith("--") or any("-" + flag not in flags for flag in arg[1:])):
                raise ValueError("File command option is outside the branch write policy.")
        elif not arg:
            raise ValueError("File commands require explicit targets.")
        else:
            operands.append(absolute(arg, cwd, paths.home))
    if program in {"cp", "mv"}:
        if len(operands) < 2:
            raise ValueError("File transfer requires explicit source and destination paths.")
        destination = operands.pop()
        for source in operands:
            if reason := _path_denial(source, paths, boundary, True, write=program == "mv"):
                raise ValueError(reason)
            target = os.path.join(destination, os.path.basename(os.path.normpath(source))) if (
                os.path.isdir(destination)
            ) else destination
            yield target
            if program == "mv":
                yield source
            if program == "cp" and source.endswith(os.sep):
                yield destination
    else:
        if not operands and program != "tee":
            raise ValueError("File commands require explicit targets.")
        yield from operands


def branch_file_denial(parsed: ParsedSegment, context: BranchCommand) -> str:
    if context.mode != "child_wt":
        return "Shell program is outside the branch policy."
    program, boundary, paths = parsed.program, context.boundary, context.paths
    subtree = program in {"mv", "rm", "rmdir", "cp"}
    for target in _branch_write_targets(program, parsed.args, parsed.command_cwd, boundary, paths):
        if os.path.realpath(target) == os.path.realpath(boundary):
            return "File commands must target a child of the branch checkout."
        if reason := _branch_write_denial(target, boundary, paths, context.scope, subtree=subtree):
            return reason
    return ""


def _operand_denial(
    parsed: ParsedSegment, cwd: str, git_cwd: str, paths: ProtectedPaths, boundary: str,
    worker: bool, *, writes: bool, slice_write: bool, branch_scope: BranchWriteScope,
) -> str:
    program, args, command_cwd = parsed.program, parsed.args, parsed.command_cwd
    if slice_write and paths.touches_slice_worktree(git_cwd, patterns=True):
        return SLICE_WORKTREE_WRITE_DENY
    if paths.protect_slice_worktrees and program == "cp" and any(
        paths.touches_slice_worktree(target, patterns=True) for target in _copy_targets(args, command_cwd, paths)
    ):
        return SLICE_WORKTREE_WRITE_DENY
    for path in parsed.operand_paths(cwd, git_cwd, paths):
        if slice_write and paths.touches_slice_worktree(path, patterns=True):
            return SLICE_WORKTREE_WRITE_DENY
        # A Git administration directory selects the repository. The Git
        # subcommand, including any required confirmation, governs its use.
        git_dir = program == "git" and os.path.basename(path) == ".git" and any(
            word.startswith(("--git-dir=", "GIT_DIR=")) for word in parsed.segment.words
        )
        if reason := _path_denial(path, paths, boundary, worker, write=writes and not git_dir, patterns=True):
            return reason
    if slice_write:
        for operand in _directory_mutation_operands(program, args):
            target = absolute(operand, command_cwd, paths.home)
            if reason := paths.directory_denial(target, root=boundary, protect=branch_scope.protect, patterns=True):
                return reason if reason == SLICE_WORKTREE_WRITE_DENY else _BRANCH_GLOB_DENY
    return ""


def _redirect_denial(
    segment: ShellCommand, cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
    branch_lead_mode: BranchLeadMode, branch_scope: BranchWriteScope,
) -> str:
    for operator, word in segment.redirects:
        if branch_lead_mode and ("<<" in operator or not word):
            return "Branch locks require literal redirect paths."
        output = ">" in operator
        if readonly and (output or not word):
            return "Read-only approvals cannot redirect output."
        for path in path_candidates(word, cwd, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=output, patterns=True):
                return reason
            if output and paths.touches_slice_worktree(path, patterns=True):
                return SLICE_WORKTREE_WRITE_DENY
            if output and branch_lead_mode == "child_wt":
                if reason := _branch_write_denial(path, boundary, paths, branch_scope):
                    return reason
    return ""
