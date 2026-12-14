"""Additional restrictions for a trusted Codex project hook. Never grants tool permissions."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re

from contracts.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_TOOL_PREFIX, mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.guard_contract import BranchBindingLookup, GuardVerdict, HostToolRequest
from vocab import BbxError

from .bbx_command import parse_invocation
from .command_policy import ASK_BBX, inspect_shell
from .host_guard import _LEASE_COMMANDS, _bbx_payload_denial, _confirmation_message, _inline_cli_args
from .policy import SLICE_WORKTREE_WRITE_DENY, ProtectedPaths, absolute
from .shell_guard import split_commands

_PATCH_TARGET = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$")
_RUNTIME = Path(__file__).resolve().parents[2]


def _inspect_patch(command: str, cwd: str, paths: ProtectedPaths) -> GuardVerdict:
    lines = command.strip().splitlines()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return GuardVerdict("deny", "Unrecognized Codex patch.")
    seen = False
    for line in lines[1:-1]:
        if not line.startswith("***") or line == "*** End of File":
            continue
        header = _PATCH_TARGET.fullmatch(line)
        if not header or not header[1].strip():
            return GuardVerdict("deny", "Unrecognized Codex patch target.")
        seen = True
        target = absolute(header[1].strip(), cwd, paths.home)
        if paths.touches(target, include_ancestors=True, git_admin=True):
            return GuardVerdict("deny", "Patch touches a protected path.")
        if paths.touches_slice_worktree(target):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY)
    return GuardVerdict("abstain") if seen else GuardVerdict("deny", "Missing patch targets.")


def _inspect_bbx(
    command: str, args: dict, cwd: str, paths: ProtectedPaths, workspace: Path,
    subagent: bool, binding: BranchBindingLookup,
) -> GuardVerdict:
    if subagent and command not in {"help", "status"}:
        return GuardVerdict("deny", "BBX dispatch and delivery require the Codex root session.")
    if reason := _bbx_payload_denial(command, args, cwd, paths, lead=False):
        return GuardVerdict("deny", reason)
    if command in _LEASE_COMMANDS or command in {"branch", "lead", "merge-main", "merge-branch"}:
        repo = Path(absolute(args["repo"], cwd, paths.home)).resolve(strict=True)
        if repo != workspace:
            return GuardVerdict("deny", "BBX target differs from the enabled Codex project.")
        if command == "branch":
            if args.get("coordinator") != "codex":
                return GuardVerdict("deny", "Use --coordinator codex when registering the branch.")
        elif binding.active_branch(repo, args["branch"]).coordinator != "codex":
            return GuardVerdict("deny", "This operation requires a Codex branch instance.")
    if command == "gc" and "apply" in args:
        return GuardVerdict("force_ask", "bbx gc --apply")
    if command in ASK_BBX:
        return GuardVerdict("ask", f"bbx {command}")
    # merge-main asks only at the OCC boundary, which revalidates after the user responds.
    return GuardVerdict("abstain")


def inspect_codex_tool(
    req: HostToolRequest, *, subagent: bool, branch_binding: BranchBindingLookup,
) -> GuardVerdict:
    """Check visible host inputs without authenticating them as AGY or granting approval."""
    try:
        home = Path.home()
        paths = replace(ProtectedPaths.for_host(home, coordinator=True), require_direct_bbx=True)
        cwd = req.cwd
        workspace = Path(req.workspace)
        tool, args = req.tool_name, req.args
        if tool in {"Bash", "apply_patch"}:
            cwd = absolute(args.get("cwd") or args.get("workdir") or ".", cwd, home)
            source = args.get("command")
            if not isinstance(source, str) or not source.strip() or "\x00" in source or paths.touches(cwd):
                return GuardVerdict("deny", "Invalid Codex command or protected working directory.")
            if tool == "apply_patch":
                return _inspect_patch(source, cwd, paths)
            segments = split_commands(source, home)
            direct = parse_invocation(segments, cwd, home)
            if direct is None:
                check = inspect_shell(segments, cwd, paths, source=source)
                if check.denied:
                    return GuardVerdict("deny", check.denied)
                if check.confirm or check.ask:
                    reasons = check.confirm_reasons or check.ask_reasons
                    return GuardVerdict("force_ask" if check.confirm else "ask",
                                        _confirmation_message("Confirm command", reasons))
                return GuardVerdict("abstain")
            parsed = direct.parsed
            if (not direct.trusted or direct.prefixed or parsed is None
                    or any(paths.touches(path) for path in direct.entry_paths)
                    or Path(direct.entry_paths[-1]).resolve() not in {
                        _RUNTIME / "bin/bbx", _RUNTIME / "assembly/bbx_cli.py",
                    }):
                return GuardVerdict("deny", "Use the current installed BBX runtime directly.")
            command = parsed.subcommand
            arguments = _inline_cli_args(parsed, direct.repo_operand)
        else:
            if tool.startswith("mcp__"):
                server, _, name = tool[5:].partition("__")
                if server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_bbx"):
                    if not name.startswith(MCP_TOOL_PREFIX):
                        return GuardVerdict("deny", "Malformed BBX MCP invocation.")
                tool = name
            normalized = normalize_host_mcp_tool(tool, args)
            if normalized is None:
                if tool.startswith(MCP_TOOL_PREFIX):
                    return GuardVerdict("deny", "Unknown BBX MCP tool.")
                return GuardVerdict("abstain")
            command, values = normalized
            arguments = dict(values)
            mcp_args_to_cli_argv(command, arguments)
        return _inspect_bbx(command, arguments, cwd, paths, workspace, subagent, branch_binding)
    except (AttributeError, BbxError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return GuardVerdict("deny", "Cannot verify Codex tool arguments or active BBX branch.")
