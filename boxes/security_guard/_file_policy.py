"""Check file operands, transfers and redirections against checkout boundaries."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from glob import has_magic, iglob
import os
import re
import stat
from typing import Literal

from ._segment import ParsedSegment
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, _BRANCH_GLOB_DENY, _OUTSIDE_ALLOW, BranchWriteScope, ProtectedPaths, absolute, contained,
    touches_named_slice,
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
_FIND_OPTIONS = r"-[HLPXEsdx]+"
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


def _transfer_operands(args: tuple[str, ...]) -> tuple[list[str], str, bool, bool]:
    operands = []
    direct = False
    recursive = False
    target_dir = ""
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        if word.startswith("--"):
            option, attached, value = word.partition("=")
            direct |= len(option) >= 5 and "--no-target-directory".startswith(option)
            recursive |= len(option) > 2 and ("--recursive".startswith(option) or "--archive".startswith(option))
            if len(option) > 2 and "--target-directory".startswith(option):
                target_dir = value if attached else next(words, "")
            elif len(option) >= 4 and "--suffix".startswith(option) and not attached:
                next(words, None)
        elif word.startswith("-") and word != "-":
            for index, flag in enumerate(word[1:], start=2):
                direct |= flag == "T"
                recursive |= flag in "arR"
                if flag in "tS":
                    value = word[index:] or next(words, "")
                    if flag == "t":
                        target_dir = value
                    break
        else:
            operands.append(word)
    return operands, target_dir, recursive, direct


def _transfer_targets(source: str, destination: str, *, into_directory: bool, copy: bool) -> Iterator[str]:
    if into_directory:
        yield os.path.join(destination, os.path.basename(os.path.normpath(source)))
        # A trailing slash or final dot can copy the contents directly into the destination.
        if not copy or not (source.endswith(os.sep) or os.path.basename(source) == "."):
            return
    yield destination


def _recursive_sources(operand: str, cwd: str, paths: ProtectedPaths) -> Iterator[str]:
    """Expand one explicit brace list and simple leaf globs, failing on uncertain sources."""
    alternatives = [operand]
    if "{" in operand or "}" in operand:
        group = re.fullmatch(r"([^{}]*)\{([^{}]+)\}([^{}]*)", operand)
        if not group or "," not in group[2] or "" in group[2].split(","):
            raise ValueError("Cannot verify brace expansion.")
        # Quoting is stripped by the shell parser. Reject a competing literal brace path.
        if any(iglob(absolute(operand, cwd, paths.home))):
            raise ValueError("Ambiguous brace expansion.")
        alternatives = [group[1] + item + group[3] for item in group[2].split(",")]
    for word in alternatives:
        source = absolute(word, cwd, paths.home)
        if not word or (word != operand and word.startswith("-")) or paths.touches(source, patterns=True):
            raise ValueError("Cannot verify copy source.")
        if not has_magic(word):
            yield source
            continue
        if has_magic(os.path.dirname(source)) or "[" in word or "**" in word:
            raise ValueError("Cannot verify copy pattern.")
        found = False
        for match in iglob(source):
            if paths.touches(match) or (os.sep not in word and os.path.basename(match).startswith("-")):
                raise ValueError("Cannot verify expanded copy source.")
            found = True
            yield match
        if not found:
            raise ValueError("Unmatched copy pattern.")


def _copy_targets(args: tuple[str, ...], cwd: str, paths: ProtectedPaths) -> Iterator[str]:
    operands, target_dir, recursive, direct = _transfer_operands(args)
    if not target_dir and len(operands) < 2:
        return
    target = target_dir or operands.pop()
    for destination in path_candidates(target, cwd, paths.home):
        yield destination
        into_directory = bool(target_dir) or not direct and _is_directory(destination)
        for operand in operands:
            sources = _recursive_sources(operand, cwd, paths) if recursive else (absolute(operand, cwd, paths.home),)
            for source in sources:
                for path in _transfer_targets(source, destination, into_directory=into_directory, copy=True):
                    yield path
                    if recursive and _recursive_copy_directory(source):
                        for child, _ in _copy_descendants(source, path):
                            yield child


def _directory_mutation_operands(program: str, args: tuple[str, ...]) -> list[str]:
    if program == "find" and "-delete" in args:
        roots = []
        words = iter(args)
        for word in words:
            if re.fullmatch(_FIND_OPTIONS, word):
                continue
            if word == "--" or word.startswith(("-O", "-D")) and len(word) > 2:
                continue
            if word == "-D":
                next(words, None)
            elif word == "-f":
                roots.append(next(words, "."))
            elif word.startswith("-") or word in {"!", "("}:
                break
            else:
                roots.append(word)
        return roots or ["."]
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
    return scope.denial(raw, boundary, subtree=subtree)


def _copy_descendants(
    source: str, target: str, *, parent_fd: int | None = None, context: BranchCommand | None = None,
) -> Iterator[tuple[str, bool]]:
    """Map each source entry to its write path without following directory links."""
    if parent_fd is None and os.path.islink(target):
        raise ValueError("Cannot verify symbolic links in a recursive copy.")
    name = source if parent_fd is None else os.path.basename(source)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                child = os.path.join(target, entry.name)
                mode = os.stat(entry.name, dir_fd=fd, follow_symlinks=False).st_mode
                original = os.path.join(source, entry.name)
                if stat.S_ISLNK(mode) and context:
                    if reason := context.paths.link_denial(
                        original, os.readlink(entry.name, dir_fd=fd), child, context.boundary, context.scope, False,
                    ):
                        raise ValueError(reason)
                if stat.S_ISLNK(mode) or os.path.islink(child):
                    raise ValueError("Cannot verify symbolic links in a recursive copy.")
                directory = stat.S_ISDIR(mode)
                yield child, directory
                if directory:
                    yield from _copy_descendants(original, child, parent_fd=fd, context=context)
    finally:
        os.close(fd)


def _recursive_copy_directory(source: str) -> bool:
    mode = os.lstat(source.rstrip(os.sep) or os.sep).st_mode
    if stat.S_ISLNK(mode):
        raise ValueError("Cannot verify symbolic links in a recursive copy.")
    return stat.S_ISDIR(mode)


def _is_directory(path: str, *, missing: bool = False) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except FileNotFoundError:
        return missing


def _branch_write_targets(
    program: str, args: tuple[str, ...], cwd: str, boundary: str, paths: ProtectedPaths,
    context: BranchCommand | None = None,
) -> Iterator[tuple[str, bool]]:
    operands = []
    recursive = False
    literal = False
    for arg in args:
        if arg == "--" and not literal:
            literal = True
        elif not literal and arg.startswith("-") and arg != "-":
            flags = _CHILD_WRITE_FLAGS[program]
            recursive |= arg == "--recursive" or not arg.startswith("--") and any(c in arg for c in "rR")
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
            if program == "cp" and recursive:
                directory = _recursive_copy_directory(source)
            else:
                directory = _is_directory(source, missing=program == "mv")
            if program == "mv":
                yield source, directory
            targets = _transfer_targets(source, destination, into_directory=_is_directory(destination),
                                        copy=program == "cp")
            for target in targets:
                yield target, directory
                if program == "cp" and directory:
                    if not recursive:
                        raise ValueError("Directory copy requires a recursive option.")
                    yield from _copy_descendants(source, target, context=context)
    else:
        if not operands and program != "tee":
            raise ValueError("File commands require explicit targets.")
        for operand in operands:
            yield operand, program == "rm" and recursive and _is_directory(operand, missing=True)


def branch_file_denial(parsed: ParsedSegment, context: BranchCommand) -> str:
    if context.mode != "child_wt":
        return "Shell program is outside the branch policy."
    program, boundary, paths = parsed.program, context.boundary, context.paths
    targets = _branch_write_targets(program, parsed.args, parsed.command_cwd, boundary, paths, context)
    for target, subtree in targets:
        if os.path.realpath(target) == os.path.realpath(boundary):
            return "File commands must target a child of the branch checkout."
        if reason := _branch_write_denial(target, boundary, paths, context.scope, subtree=subtree):
            return reason
    return ""


def _directory_mutations(parsed: ParsedSegment, paths: ProtectedPaths) -> Iterator[tuple[str, str]]:
    program, args, cwd = parsed.program, parsed.args, parsed.command_cwd
    if program != "mv":
        for operand in _directory_mutation_operands(program, args):
            for path in path_candidates(operand, cwd, paths.home):
                yield path, ""
        return
    operands, target_dir, _, direct = _transfer_operands(args)
    if not operands:
        return
    target = target_dir or operands.pop()
    for destination in path_candidates(target, cwd, paths.home):
        into_directory = bool(target_dir) or not direct and _is_directory(destination)
        for operand in operands:
            for source in path_candidates(operand, cwd, paths.home):
                for mapped in _transfer_targets(source, destination, into_directory=into_directory, copy=False):
                    yield source, mapped


def _directory_mutation_denial(
    parsed: ParsedSegment, paths: ProtectedPaths, boundary: str, worker: bool, child_wt: bool,
    branch_scope: BranchWriteScope, chained: bool,
) -> str:
    program, args = parsed.program, parsed.args
    if program == "find" and "-delete" in args and "-files0-from" in args:
        return "Cannot verify indirect find deletion roots."
    follows_links = program == "find" and any(
        arg == "-follow" or re.fullmatch(_FIND_OPTIONS, arg) and ("H" in arg or "L" in arg) for arg in args
    )
    for target, destination in _directory_mutations(parsed, paths):
        # A later write can append an unchecked suffix to a relocated link.
        # A find traversal that follows links can also reach unscanned descendants.
        if reason := paths.directory_denial(
            target, root=boundary, scope=branch_scope, patterns=not worker,
            destination=destination, reject_links=follows_links or (bool(destination) and chained),
        ):
            if child_wt and reason not in (SLICE_WORKTREE_WRITE_DENY, _OUTSIDE_ALLOW):
                return _BRANCH_GLOB_DENY
            return reason
    return ""


def _operand_denial(
    parsed: ParsedSegment, cwd: str, git_cwd: str, paths: ProtectedPaths, boundary: str,
    worker: bool, *, writes: bool, slice_write: bool, child_wt: bool, branch_scope: BranchWriteScope,
    chained: bool,
) -> str:
    program, command_cwd = parsed.program, parsed.command_cwd
    if slice_write and paths.touches_slice_worktree(git_cwd, patterns=True):
        return SLICE_WORKTREE_WRITE_DENY
    if paths.protect_slice_worktrees and program == "cp" and not child_wt:
        try:
            for target in _copy_targets(parsed.args, command_cwd, paths):
                if paths.touches_slice_worktree(target, patterns=True):
                    return SLICE_WORKTREE_WRITE_DENY
                if reason := _path_denial(target, paths, boundary, worker, write=True, patterns=True):
                    return reason
        except (OSError, ValueError):
            return "Cannot verify copy targets."
    for path in parsed.operand_paths(cwd, git_cwd, paths):
        if slice_write and paths.touches_slice_worktree(path, patterns=True):
            return SLICE_WORKTREE_WRITE_DENY
        # A Git administration directory selects the repository. The Git
        # subcommand, including any required confirmation, governs its use.
        git_dir = program == "git" and os.path.basename(path) == ".git" and any(
            word.startswith(("--git-dir=", "GIT_DIR=")) for word in parsed.segment.words
        )
        if reason := _path_denial(
            path, paths, boundary, worker, write=writes and not git_dir,
            patterns=not (child_wt and parsed.literal_pathspecs),
        ):
            return reason
    if slice_write or paths.turn is not None:
        return _directory_mutation_denial(parsed, paths, boundary, worker, child_wt, branch_scope, chained)
    return ""


def _redirect_denial(
    segment: ShellCommand, cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
    branch_lead_mode: BranchLeadMode, branch_scope: BranchWriteScope,
) -> str:
    for operator, word in segment.redirects:
        if branch_lead_mode and ("<<" in operator or not word):
            return "Branch locks require literal redirect paths."
        if "<<" in operator and segment.heredoc_quoted:
            continue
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
