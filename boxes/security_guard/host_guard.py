"""Slot-2 host tool decisions based on authenticated identity and visible operands."""

from __future__ import annotations

import os
from pathlib import Path

from contracts.guard_contract import GuardVerdict, HostToolRequest, SessionIdentity, SliceBindingLookup, VerdictAction
from vocab.ids import parse_run_id, parse_slice_id

from .bbx_command import BbxInvocation, parse_invocation
from .command_policy import CONFIRM_BBX, inspect_shell
from .policy import ProtectedPaths, absolute, authenticate, contained, path_forms
from .shell_guard import split_commands


_FILE_EDITS = frozenset({
    "apply_patch", "copy_file", "create_directory", "create_file", "delete_directory", "delete_file", "edit_file",
    "move_file", "multi_replace_file_content", "remove_file", "rename_file", "replace_file_content",
    "write_file", "write_to_file",
})
_FILE_READS = frozenset({
    "find_by_name", "grep_search", "list_dir", "read_file", "view_code_item", "view_file", "view_file_outline",
})
_PATH_KEYS = frozenset({
    "absolutepath", "directorypath", "file", "filepath", "filepaths", "path", "paths", "searchdirectory",
    "searchpath", "searchpaths", "targetfile", "sourcepath", "destinationpath", "targetpath", "oldpath", "newpath",
    "source", "destination",
})
_BOUND_COMMANDS = frozenset({"run", "reverify", "stage", "recast"})
_READ_BBX = frozenset({"help", "status", "probe", "gc"})
_COORDINATOR_BBX = _READ_BBX | _BOUND_COMMANDS | {"child-create", "batch-init", "run-batch", "land-batch", "exec"}


def _tool_paths(args: dict, cwd: str, home: Path) -> list[str]:
    paths = []
    for key, value in args.items():
        if key.replace("_", "") not in _PATH_KEYS:
            continue
        for path in value if isinstance(value, (list, tuple)) else (value,):
            if not isinstance(path, str):
                raise ValueError("Malformed tool path")
            if path:
                paths.append(absolute(path, cwd, home))
    return paths


def _locked_bbx(
    invocation: BbxInvocation,
    identity: SessionIdentity,
    cwd: str,
    home: Path,
    lookup: SliceBindingLookup | None,
) -> str:
    command = invocation.parsed
    lock = identity.lock
    if lock is None or not invocation.trusted or invocation.prefixed:
        return "Locked BBX execution requires a trusted direct invocation."
    if command.subcommand == "gc" and "--apply" in command.options:
        return "Applying Git cleanup requires the coordinator."
    if command.subcommand not in _READ_BBX and (
        lock.role != "squad_lead"
        or command.subcommand not in _BOUND_COMMANDS
    ):
        return "The locked role cannot execute this BBX command."
    if invocation.repo_operand and (
        not lock.repo or path_forms(absolute(invocation.repo_operand, cwd, home)) != path_forms(lock.repo)
    ):
        return "BBX repository argument differs from the lock."
    if any(not contained(absolute(path, cwd, home), lock.wt) for path in invocation.file_operands):
        return "BBX file argument is outside the locked worktree."
    if command.subcommand not in _BOUND_COMMANDS:
        return ""
    try:
        _, raw_run, raw_slice = command.positionals
        run_id = parse_run_id(raw_run)
        slice_id = parse_slice_id(raw_slice)
        if (
            slice_id == lock.task and lookup is not None
            and lookup(Path(command.repo_path), run_id, slice_id, Path(lock.wt).resolve()) is True
        ):
            return ""
    except Exception:
        # The injected lookup is an authorization dependency. Errors fail closed.
        pass
    return "BBX run and slice are not bound to the locked worktree."


def _command_verdict(
    source: str,
    cwd: str,
    protected: ProtectedPaths,
    identity: SessionIdentity,
    lookup: SliceBindingLookup | None,
) -> tuple[VerdictAction, str]:
    if not source.strip() or "\x00" in source:
        return "deny", "Shell command is missing or malformed."
    lock = identity.lock
    if lock is not None:
        allowed_roots = (lock.wt, lock.repo) if lock.role == "squad_lead" and lock.repo else (lock.wt,)
        if not any(contained(cwd, root) for root in allowed_roots):
            return "deny", "Command working directory is outside the locked worktree."
    segments = split_commands(source, protected.home)
    invocation = parse_invocation(segments, cwd, protected.home)
    if invocation is not None and invocation.trusted and not invocation.prefixed:
        operands = (*invocation.entry_paths, *invocation.file_operands, invocation.repo_operand)
        if any(protected.touches(absolute(path, cwd, protected.home)) for path in operands if path):
            return "deny", "BBX command touches a protected path."
        subcommand = invocation.parsed.subcommand
        if lock is not None:
            reason = _locked_bbx(invocation, identity, cwd, protected.home, lookup)
            return ("deny", reason) if reason else ("allow", "")
        if subcommand in CONFIRM_BBX or subcommand == "gc" and "--apply" in invocation.parsed.options:
            return "force_ask", "BBX operation requires host confirmation."
        if subcommand in _COORDINATOR_BBX:
            return "allow", ""

    check = inspect_shell(
        segments, cwd, protected, boundary=lock.wt if lock is not None else "", worker=lock is not None,
    )
    if check.denied:
        return "deny", check.denied
    if check.confirm:
        return "force_ask", "Operation requires host confirmation."
    return ("allow", "") if lock is not None else ("abstain", "")


def evaluate_host_tool(req: HostToolRequest, *, slice_lookup: SliceBindingLookup | None = None) -> GuardVerdict:
    identity = authenticate(req)
    coordinator = identity.kind == "coordinator"
    tool = req.tool_name.lower()
    writes = tool in _FILE_EDITS
    shell = tool == "run_command"
    if identity.kind == "untrusted" and (writes or shell):
        return GuardVerdict("deny", "Tool requires an authenticated session.", identity)
    if tool == "apply_patch":
        return GuardVerdict("deny", "File patch requests require the RPC approval policy.", identity)

    try:
        home = Path.home()
        protected = ProtectedPaths.for_host(home, coordinator=coordinator)
        args = {key.lower(): value for key, value in req.args.items()}
        base = absolute(req.cwd or req.workspace or ".", os.getcwd(), home)
        cwd = absolute(args.get("cwd") or ".", base, home)
        targets = _tool_paths(args, cwd, home)
        if protected.touches(cwd) or any(protected.touches(path, include_ancestors=writes) for path in targets):
            return GuardVerdict("deny", "Tool touches a protected path.", identity)
        lock = identity.lock
        if lock is not None and writes:
            if (
                not all(contained(path, lock.wt) for path in targets or [cwd])
                or args.get("cwd") and not contained(cwd, lock.wt)
            ):
                return GuardVerdict("deny", "Tool edit target is outside the locked worktree.", identity)
        if shell:
            command = args.get("commandline", args.get("command_line", args.get("command", "")))
            action, reason = _command_verdict(command, cwd, protected, identity, slice_lookup)
            return GuardVerdict(action, reason, identity)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return GuardVerdict("deny", "Tool paths or arguments cannot be verified.", identity)
    if identity.kind != "untrusted" and (writes or tool in _FILE_READS):
        return GuardVerdict("allow", identity=identity)
    return GuardVerdict("abstain", identity=identity)
