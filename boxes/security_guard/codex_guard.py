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
from contracts.primitives.runtime_env import resolve_host_home
from vocab import BbxError
from vocab.ids import DELEGATION_BRANCH_SEP, parse_branch_ref

from .bbx_command import parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, force_ask_flag, inspect_shell
from ._bbx_policy import (
    _LEASE_COMMANDS, _bbx_payload_denial, _branch_status, _confirmation_message, _host_denial, _inline_cli_args,
    _inline_edit_denial, _reserved_branch, _submit_denial,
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


def _register_branch(repo: Path, args: dict, binding: BranchBindingLookup) -> str:
    if args.get("coordinator") != "codex":
        return "Use --coordinator codex when registering the branch."
    return ""


def _active_instance(repo: Path, args: dict, binding: BranchBindingLookup) -> str:
    snapshot = binding.active_branch(repo, args["branch"])
    if snapshot.coordinator != "codex":
        return "This operation requires a Codex branch instance."
    if "slices" in args and (denial := _inline_edit_denial(args, snapshot.contract.protect)):
        return denial.reason
    return ""


def _delegation_parent(repo: Path, args: dict, binding: BranchBindingLookup) -> str:
    branch = args["branch"]
    if args["action"] != "open":
        status = _branch_status(binding, str(repo), branch)
        branch = branch.rpartition(DELEGATION_BRANCH_SEP)[0]
        if (status.registered is not True or not status.delegation_id
                or status.delegation_parent_ref != parse_branch_ref(branch)):
            return "Cannot verify the delegation parent."
    snapshot = binding.active_branch(repo, branch)
    if (snapshot.coordinator != "codex" or snapshot.target_ref != parse_branch_ref(branch)
            or snapshot.contract.delegation_depth != 0 or snapshot.contract.delegation_id):
        return "This operation requires a Codex branch instance."
    return ""


_PROJECT_CHECKS = {
    **dict.fromkeys(_LEASE_COMMANDS | {"lead", "merge-main", "merge-branch"}, _active_instance),
    "branch": _register_branch,
    "delegate": _delegation_parent,
}


def _inspect_bbx(
    command: str, args: dict, cwd: str, paths: ProtectedPaths, workspace: Path,
    subagent: bool, binding: BranchBindingLookup,
) -> GuardVerdict:
    if command == "consult" or subagent and command not in get_guard_policy().host_roles.codex_subagent_bbx:
        return _host_denial("BBX dispatch and delivery require the Codex root session.", "guard:host.bbx_role_denied")
    if reason := _bbx_payload_denial(command, args, cwd, paths, lead=False):
        return _host_denial(reason)
    if _reserved_branch(command, args):
        return _host_denial("Reserved delegation branch.", "guard:host.branch_protect")
    if check := _PROJECT_CHECKS.get(command):
        repo = Path(absolute(args["repo"], cwd, paths.home)).resolve(strict=True)
        if repo != workspace:
            return _host_denial("BBX target differs from the enabled Codex project.", "guard:host.branch_protect")
        if reason := check(repo, args, binding):
            return _host_denial(reason, "guard:host.branch_protect")
    if command == "submit" and (denial := _submit_denial(args)):
        return denial
    if command == "update-spec" and (denial := _inline_edit_denial(args)):
        return denial
    # merge-main asks only at the OCC boundary, which revalidates after the user responds.
    flag = force_ask_flag(command, args)
    if flag or command in FORCE_ASK_BBX and command != "merge-main":
        return GuardVerdict("force_ask", f"bbx {command} {flag}".rstrip(), rule="guard:host.confirm_command")
    if command in ASK_BBX:
        return GuardVerdict("ask", f"bbx {command}", rule="guard:host.confirm_command")
    return GuardVerdict("abstain")


def _inspect_bash(source: str, cwd: str, paths: ProtectedPaths) -> GuardVerdict | tuple[str, dict]:
    segments = split_commands(source, paths.home)
    direct = parse_invocation(segments, cwd, paths.home)
    if direct is None:
        check = inspect_shell(segments, cwd, paths)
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
    return command, arguments


def _inspect_mcp(tool: str, args) -> GuardVerdict | tuple[str, dict]:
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
    return command, arguments


_TOOL_HANDLERS = {"Bash": _inspect_bash, "apply_patch": _inspect_patch}


def inspect_codex_tool(
    req: HostToolRequest, *, subagent: bool = False, branch_binding: BranchBindingLookup,
) -> GuardVerdict:
    """Check visible host inputs without authenticating them as AGY or granting approval."""
    try:
        home = resolve_host_home()
        subagent = bool(subagent or req.subagent)
        role = "subagent" if subagent else "coordinator"
        paths = replace(ProtectedPaths.for_host(home, host_role=role), require_direct_bbx=True)
        cwd = req.cwd
        workspace = Path(req.workspace)
        tool, args = req.tool_name, req.args
        if handler := _TOOL_HANDLERS.get(tool):
            cwd = absolute(args.get("cwd") or args.get("workdir") or ".", cwd, home)
            source = args.get("command")
            if not isinstance(source, str) or not source.strip() or "\x00" in source:
                return _host_denial("Invalid Codex command.", "guard:host.invalid_request")
            if paths.touches(cwd):
                return _host_denial("Protected Codex working directory.")
            result = handler(source, cwd, paths)
        else:
            result = _inspect_mcp(tool, args)
        if isinstance(result, GuardVerdict):
            return result
        return _inspect_bbx(*result, cwd, paths, workspace, subagent, branch_binding)
    except (AttributeError, BbxError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return _host_denial("Cannot verify Codex tool arguments or active BBX branch.", "guard:host.invalid_request")
