"""Enforce the frozen RPC sandbox and worker shell restrictions."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from contracts.ports.guard_contract import TurnSandboxPolicy

from ._file_policy import (
    _CHILD_WRITE_FLAGS, _CONTROL, _FIND_MUTATING_ACTIONS, _REMOVAL, _RG_EXEC_OPTIONS, _SLICE_READONLY_PROGRAMS,
    _flag_present,
)
from ._git_policy import _CHILD_GIT_WRITES, _GIT_READ, _git_external_option
from ._git_scan import git_overrides
from ._segment import ParsedSegment
from .policy import ProtectedPaths, _traverse_checkout, absolute, contained, strict_child
from .shell_guard import SHELLS


@dataclass(frozen=True)
class CommandCheck:
    denied: str = ""
    confirm: bool = False
    ask: bool = False
    confirm_reasons: tuple[str, ...] = ()
    ask_reasons: tuple[str, ...] = ()
    rule: str = ""


_RPC_LOCAL_GIT = _CHILD_GIT_WRITES | {
    "switch", "checkout", "branch", "bisect", "read-tree", "update-ref", "rm", "mv", "clean", "stash",
}
_RPC_PROGRAMS = _SLICE_READONLY_PROGRAMS.union(_CHILD_WRITE_FLAGS) | {
    "cd", "jq", "cut", "tr", "sort", "uniq",
}


def _rpc_git_admin_denied(cwd: str, paths: ProtectedPaths, policy: TurnSandboxPolicy, writes: bool) -> bool:
    route = _traverse_checkout(cwd, policy.cwd)
    if policy.git_dir_access == "none" or not route or route.dangling:
        return True
    # Git discovers .git upwards from its effective -C directory. Read-only roles
    # may use metadata implicitly, while explicit .git operands remain restricted.
    protected = ProtectedPaths(paths.home, paths.roots, readonly_roots=paths.readonly_roots)
    for start in map(Path, route.targets):
        for folder in (start, *start.parents):
            admin = folder / ".git"
            if not contained(str(admin), policy.cwd) or protected.touches(
                str(admin), include_ancestors=True, write=writes,
            ):
                return True
            # Only the OCC-bound worktree has an independently verified gitfile.
            if admin.is_file() and not (policy.graph_dir and str(folder) == policy.cwd):
                return True
            if os.path.lexists(admin / "commondir"):
                return True
            if str(folder) == policy.cwd:
                break
    if policy.graph_dir:
        store = os.path.join(policy.graph_dir, ".git")
        if not contained(store, policy.graph_dir) or protected.touches(store, include_ancestors=True, write=writes):
            return True
    return False


def _rpc_git_denial(parsed: ParsedSegment, policy: TurnSandboxPolicy) -> CommandCheck | None:
    subcommand = parsed.git_subcommand
    if (
        subcommand not in _GIT_READ and (not policy.allow_git_write or subcommand not in _RPC_LOCAL_GIT)
        or any(option.directory is None for option in git_overrides(parsed.git_options))
        or _git_external_option(parsed.git_args)
        or subcommand == "cat-file" and _flag_present(parsed.git_args, frozenset({"--filters", "--follow-symlinks"}))
    ):
        return CommandCheck(
            "Git operation is outside this turn. Workers must report changes in deliverables.",
            rule="guard:rpc.git_write_denied",
        )
    if subcommand == "bisect" and "run" in parsed.git_args:
        return CommandCheck("Cannot approve external bisect commands.", rule="guard:rpc.escalation_denied")
    return None


def _rpc_command_denial(parsed: ParsedSegment, policy: TurnSandboxPolicy) -> CommandCheck | None:
    program, segment = parsed.program, parsed.segment
    if program == "jj" and not policy.allow_jj:
        return CommandCheck("The host OCC manages the workspace. Do not run jj.", rule="guard:rpc.jj_denied")
    if program == "git" and (denial := _rpc_git_denial(parsed, policy)):
        return denial
    if (
        not segment.literal or segment.assignments or segment.separator not in _CONTROL
        or segment.words != parsed.words or parsed.words and "/" in parsed.words[0]
        or program and program not in _RPC_PROGRAMS and program not in {"git", "jj"} and not parsed.nested_shell
        or parsed.nested_shell and len(parsed.args) != 2
        or any(arg.startswith("-") and "/" in arg.partition("=")[0] for arg in parsed.args)
        or program == "find" and _flag_present(parsed.args, _FIND_MUTATING_ACTIONS)
        or program == "rg" and _flag_present(parsed.args, _RG_EXEC_OPTIONS)
        or program == "file" and any(arg.startswith("-") for arg in parsed.args)
        or program == "sort" and any(arg.startswith(("--compress", "-o")) for arg in parsed.args)
        or program == "uniq" and len(parsed.args) > 1
        or program in {"printf", "test", "["} and "-v" in parsed.args
        or any(not word or "<<" in op for op, word in segment.redirects)
    ):
        return CommandCheck("Command cannot be confined to the turn policy.", rule="guard:rpc.escalation_denied")
    return None


def _worker_denial(
    parsed: ParsedSegment, paths: ProtectedPaths, boundary: str, readonly: bool, writes: bool, requires_approval: bool,
) -> str:
    program, args = parsed.program, parsed.args
    segment, words = parsed.segment, parsed.words
    if requires_approval or parsed.bbx:
        return "This command requires the coordinator or a direct, bound BBX invocation."
    if program in _REMOVAL:
        roots = paths.turn.writable_roots if paths.turn else (boundary or paths.checkout,)
        operands = args[args.index("--") + 1:] if "--" in args else tuple(arg for arg in args if not arg.startswith("-"))
        for operand in operands:
            target = absolute(operand, parsed.command_cwd, paths.home)
            if not any(strict_child(target, root) for root in roots):
                return "Removal must target a child of a writable root."
    if readonly and (
        not segment.literal
        or segment.separator not in _CONTROL
        or segment.assignments
        or "/" in (words[0] if words else "")
        or writes
        or program in SHELLS and not parsed.nested_shell
        or program in (".", "eval", "source")
        or program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
    ):
        return "Read-only approvals disallow write operations or unverifiable shell syntax."
    return ""
