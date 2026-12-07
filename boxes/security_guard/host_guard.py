"""Slot-2 host tool decisions based on authenticated identity and visible operands."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path

from contracts.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_SERVER_KEY, extract_mcp_host_path_access, extract_mcp_verify_cmds,
    mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.guard_contract import GuardVerdict, HostToolRequest, SessionIdentity, SliceBindingLookup, VerdictAction
from vocab.ids import parse_run_id, parse_slice_id

from .bbx_command import BbxInvocation, parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, inspect_shell
from .policy import SLICE_WORKTREE_WRITE_DENY, ProtectedPaths, absolute, authenticate, contained, path_forms
from .shell_guard import split_commands


_DIRECTORY_MUTATIONS = frozenset({
    "delete_directory", "delete_file", "move_file", "remove_file", "rename_file",
})
_FILE_EDITS = _DIRECTORY_MUTATIONS | frozenset({
    "apply_patch", "copy_file", "create_directory", "create_file", "edit_file",
    "multi_replace_file_content", "replace_file_content",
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
_BOUND_COMMANDS = frozenset({"run", "reverify", "recast"})
_READ_BBX = frozenset({"help", "status", "gc"})
_COORDINATOR_BBX = _READ_BBX | _BOUND_COMMANDS | {"work", "land-batch", "exec"}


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
    if lock is None or command is None or not invocation.trusted or invocation.prefixed:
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


def _inline_cli_args(options: Mapping[str, str]) -> dict:
    args = {"verify_cmd": options.get("--verify-cmd")}
    for key in ("slices", "patch"):
        value = options.get("--" + key)
        if value is not None and value != "-":
            args[key] = json.loads(value)
    return args


def _bbx_payload_denial(
    subcommand: str, repo: str | None, args: Mapping, cwd: str, protected: ProtectedPaths,
) -> str:
    if repo and protected.touches(repo, include_ancestors=True, write=subcommand not in {"exec", "status"}):
        return "BBX repository contains a protected path."
    verify_cmds = extract_mcp_verify_cmds(subcommand, args)
    if verify_cmds:
        worker_paths = ProtectedPaths.for_host(protected.home, coordinator=False)
        for command in verify_cmds:
            check = inspect_shell(split_commands(command, protected.home), cwd, worker_paths, worker=True)
            if "\x00" in command or check.denied or check.confirm or check.ask:
                return "BBX verification command is disallowed."
    return ""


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
        command = invocation.parsed
        if command is None:
            return "deny", "Invalid BBX subcommand or arguments."
        operands = (*invocation.entry_paths, *invocation.file_operands)
        if any(protected.touches(absolute(path, cwd, protected.home)) for path in operands if path):
            return "deny", "BBX command touches a protected path."
        output = command.options.get("--out")
        if output is not None:
            output_path = absolute(output, cwd, protected.home)
            if protected.touches(output_path, include_ancestors=True):
                return "deny", "BBX output touches a protected path."
            if protected.touches_slice_worktree(output_path):
                return "deny", SLICE_WORKTREE_WRITE_DENY
        subcommand = command.subcommand
        repo = absolute(invocation.repo_operand, cwd, protected.home) if invocation.repo_operand else None
        if reason := _bbx_payload_denial(subcommand, repo, _inline_cli_args(command.options), cwd, protected):
            return "deny", reason
        if lock is not None:
            reason = _locked_bbx(invocation, identity, cwd, protected.home, lookup)
            return ("deny", reason) if reason else ("allow", "")
        if subcommand in FORCE_ASK_BBX or (subcommand == "gc" and "--apply" in command.options):
            return "force_ask", "BBX operation requires host confirmation."
        if subcommand in ASK_BBX:
            return "ask", "BBX operation requires host confirmation."
        if subcommand in _COORDINATOR_BBX:
            return "allow", ""

    check = inspect_shell(
        segments, cwd, protected, source=source,
        boundary=lock.wt if lock is not None else "", worker=lock is not None,
    )
    if check.denied:
        return "deny", check.denied
    if check.confirm:
        return "force_ask", "Operation requires host confirmation."
    if check.ask:
        return "ask", "BBX operation requires host confirmation."
    return ("allow", "") if lock is not None else ("abstain", "")


def _mcp_verdict(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, identity: SessionIdentity,
) -> GuardVerdict:
    mcp_args_to_cli_argv(subcommand, args)
    operands = extract_mcp_host_path_access(subcommand, args)
    if protected.touches(cwd) or any(
        protected.touches(path, include_ancestors=is_write)
        for path, is_write in operands
    ):
        return GuardVerdict("deny", "BBX MCP operation touches a protected path.", identity)
    if any(is_write and protected.touches_slice_worktree(path) for path, is_write in operands):
        return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity)
    if reason := _bbx_payload_denial(subcommand, args.get("repo"), args, cwd, protected):
        return GuardVerdict("deny", reason, identity)
    if subcommand in FORCE_ASK_BBX:
        return GuardVerdict("force_ask", "BBX operation requires host confirmation.", identity)
    if subcommand in ASK_BBX:
        return GuardVerdict("ask", "BBX operation requires host confirmation.", identity)
    return GuardVerdict("allow", identity=identity)


def evaluate_host_tool(req: HostToolRequest, *, slice_lookup: SliceBindingLookup | None = None) -> GuardVerdict:
    identity = authenticate(req)
    coordinator = identity.kind == "coordinator"
    tool = req.tool_name.lower()
    writes = tool in _FILE_EDITS
    shell = tool == "run_command"
    if identity.kind == "untrusted" and (writes or shell):
        return GuardVerdict("deny", "Tool requires an authenticated session.", identity)
    if tool in ("apply_patch", "applypatch"):
        return GuardVerdict("deny", "File patch requests require the RPC approval policy.", identity)

    try:
        mcp = normalize_host_mcp_tool(req.tool_name, req.args)
        if mcp is not None and not coordinator:
            return GuardVerdict("deny", "BBX MCP operations require the coordinator.", identity)
        if mcp is None and req.tool_name == "call_mcp_tool":
            server = req.args.get("ServerName", req.args.get("serverName"))
            if isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_" + MCP_SERVER_KEY)):
                return GuardVerdict("deny", "Unknown or malformed BBX MCP tool.", identity)

        home = Path.home()
        protected = ProtectedPaths.for_host(home, coordinator=coordinator)
        base = absolute(req.cwd or req.workspace or ".", os.getcwd(), home)
        if mcp is not None:
            subcommand, mcp_args = mcp
            return _mcp_verdict(subcommand, mcp_args, base, protected, identity)

        args = {key.lower(): value for key, value in req.args.items()}
        cwd = absolute(args.get("cwd") or ".", base, home)
        targets = _tool_paths(args, cwd, home)
        if protected.touches(cwd, include_ancestors=writes and not targets) or any(
            protected.touches(path, include_ancestors=writes) for path in targets
        ):
            return GuardVerdict("deny", "Tool touches a protected path.", identity)
        if writes and any(protected.touches_slice_worktree(path) for path in targets or [cwd]):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity)
        if tool in _DIRECTORY_MUTATIONS and any(protected.contains_slice_worktrees(path) for path in targets):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity)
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
