"""Additional restrictions for a trusted Codex project hook. Never grants tool permissions."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re

from contracts.cli.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_TOOL_PREFIX, mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import BranchBindingLookup, GuardVerdict, HostToolRequest
from vocab import BbxError
from vocab.ids import parse_branch_ref

from .bbx_command import parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, force_ask_flag, inspect_shell
from .host_guard import (
    _LEASE_COMMANDS, _bbx_payload_denial, _branch_status, _confirmation_message, _host_denial, _inline_cli_args,
)
from .policy import SLICE_WORKTREE_WRITE_DENY, ProtectedPaths, absolute
from .shell_guard import split_commands

_PATCH_TARGET = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$")
_RUNTIME = Path(__file__).resolve().parents[2]


def _inspect_patch(command: str, cwd: str, paths: ProtectedPaths) -> GuardVerdict:
    lines = command.strip().splitlines()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return _host_denial("Unrecognized Codex patch.", "guard:host.invalid_request")
    seen = False
    for line in lines[1:-1]:
        if not line.startswith("***") or line == "*** End of File":
            continue
        header = _PATCH_TARGET.fullmatch(line)
        if not header or not header[1].strip():
            return _host_denial("Unrecognized Codex patch target.", "guard:host.invalid_request")
        seen = True
        target = absolute(header[1].strip(), cwd, paths.home)
        if paths.touches(target, include_ancestors=True, git_admin=True):
            return _host_denial("Patch touches a protected path.")
        if paths.touches_slice_worktree(target):
            return _host_denial(SLICE_WORKTREE_WRITE_DENY)
    return GuardVerdict("abstain") if seen else _host_denial("Missing patch targets.", "guard:host.invalid_request")


def _inspect_bbx(
    command: str, args: dict, cwd: str, paths: ProtectedPaths, workspace: Path,
    subagent: bool, binding: BranchBindingLookup,
) -> GuardVerdict:
    if subagent and command not in get_guard_policy().host_roles.codex_subagent_bbx:
        return _host_denial("BBX dispatch and delivery require the Codex root session.", "guard:host.bbx_role_denied")
    if reason := _bbx_payload_denial(command, args, cwd, paths, lead=False):
        return _host_denial(reason)
    if command in _LEASE_COMMANDS or command in {"branch", "delegate", "lead", "merge-main", "merge-branch"}:
        repo = Path(absolute(args["repo"], cwd, paths.home)).resolve(strict=True)
        if repo != workspace:
            return _host_denial("BBX target differs from the enabled Codex project.", "guard:host.branch_protect")
        if command == "branch":
            if args.get("coordinator") != "codex":
                return _host_denial("Use --coordinator codex when registering the branch.", "guard:host.branch_protect")
        else:
            branch = args["branch"]
            if command == "delegate" and args["action"] != "open":
                # Takeover targets an escalated child. The active instance to authorize is its parent.
                status = _branch_status(binding, str(repo), branch)
                branch = branch.rpartition("--dep-")[0]
                if (status.registered is not True or not status.delegation_id
                        or status.delegation_parent_ref != parse_branch_ref(branch)):
                    return _host_denial("Cannot verify the delegation parent.", "guard:host.branch_protect")
            snapshot = binding.active_branch(repo, branch)
            if snapshot.coordinator != "codex" or (
                command == "delegate" and (
                    snapshot.target_ref != parse_branch_ref(branch)
                    or snapshot.contract.delegation_depth != 0 or snapshot.contract.delegation_id
                )
            ):
                return _host_denial("This operation requires a Codex branch instance.", "guard:host.branch_protect")
    # merge-main asks only at the OCC boundary, which revalidates after the user responds.
    flag = force_ask_flag(command, args)
    if flag or command in FORCE_ASK_BBX and command != "merge-main":
        return GuardVerdict("force_ask", f"bbx {command} {flag}".rstrip(), rule="guard:host.confirm_command")
    if command in ASK_BBX:
        return GuardVerdict("ask", f"bbx {command}", rule="guard:host.confirm_command")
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
            if not isinstance(source, str) or not source.strip() or "\x00" in source:
                return _host_denial("Invalid Codex command.", "guard:host.invalid_request")
            if paths.touches(cwd):
                return _host_denial("Protected Codex working directory.")
            if tool == "apply_patch":
                return _inspect_patch(source, cwd, paths)
            segments = split_commands(source, home)
            direct = parse_invocation(segments, cwd, home)
            if direct is None:
                check = inspect_shell(segments, cwd, paths, source=source)
                if check.denied:
                    return _host_denial(check.denied, check.rule or "guard:host.protected_path")
                if check.confirm or check.ask:
                    reasons = check.confirm_reasons or check.ask_reasons
                    return GuardVerdict(
                        "force_ask" if check.confirm else "ask", _confirmation_message("Confirm command", reasons),
                        rule="guard:host.confirm_command",
                    )
                return GuardVerdict("abstain")
            parsed = direct.parsed
            if (not direct.trusted or direct.prefixed or parsed is None
                    or any(paths.touches(path) for path in direct.entry_paths)
                    or Path(direct.entry_paths[-1]).resolve() not in {
                        _RUNTIME / "bin/bbx", _RUNTIME / "assembly/bbx_cli.py",
                    }):
                return _host_denial("Use the current installed BBX runtime directly.", "guard:host.invalid_request")
            command = parsed.subcommand
            arguments = _inline_cli_args(parsed, direct.repo_operand)
        else:
            if tool.startswith("mcp__"):
                server, _, name = tool[5:].partition("__")
                if server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_bbx"):
                    if not name.startswith(MCP_TOOL_PREFIX):
                        return _host_denial("Malformed BBX MCP invocation.", "guard:host.invalid_request")
                tool = name
            normalized = normalize_host_mcp_tool(tool, args)
            if normalized is None:
                if tool.startswith(MCP_TOOL_PREFIX):
                    return _host_denial("Unknown BBX MCP tool.", "guard:host.invalid_request")
                return GuardVerdict("abstain")
            command, values = normalized
            arguments = dict(values)
            mcp_args_to_cli_argv(command, arguments)
        return _inspect_bbx(command, arguments, cwd, paths, workspace, subagent, branch_binding)
    except (AttributeError, BbxError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return _host_denial("Cannot verify Codex tool arguments or active BBX branch.", "guard:host.invalid_request")
