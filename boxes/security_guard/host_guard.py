"""Slot-2 host tool decisions based on authenticated identity and visible operands."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
import os
from pathlib import Path
import shlex

from contracts.cli.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_SERVER_KEY, MCP_TOOL_PREFIX, mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import (
    BranchBindingLookup, BranchWorktreeStatus, GuardVerdict, HostToolRequest, SessionIdentity, SubagentLock,
)
from contracts.ports.lead_contract import DEPUTY_AGENT, RELAY_AGENT, SQUAD_AGENT
from contracts.primitives.json_strict import load_json_strict
from contracts.primitives.runtime_env import resolve_host_home
from vocab.errors import BbxError
from vocab.ids import MAIN_REF, parse_branch_ref

from ._auth import authenticate
from ._bbx_policy import (
    _bbx_payload_denial, _branch_status, _check_branch_bbx, _confirmation_message, _deputy_status,
    _effective_protect, _host_denial, _inline_cli_args, _inline_edit_denial, _lead_delegation_allowed,
    _reserved_branch, _session_scratch, _submit_denial, _write_scope,
)
from ._file_policy import _is_directory
from ._git_scan import git_invocation, git_overrides
from .bbx_command import parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, BranchLeadMode, force_ask_flag, inspect_shell
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, _OUTSIDE_ALLOW, BranchWriteScope, ProtectedPaths, absolute, contained,
    path_forms, touches_named_slice,
)
from .relay import relay_verdict
from .shell_guard import ShellCommand, split_commands


_MOVE_TOOLS = frozenset({"move_file", "rename_file", "move_directory", "rename_directory"})
_DIRECTORY_MUTATIONS = _MOVE_TOOLS | {"delete_directory", "delete_file", "remove_directory", "remove_file"}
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
_ROLES = get_guard_policy().host_roles
_SPAWN_TOOLS = frozenset({"invoke_subagent", "define_subagent", "manage_subagents", "run_workflow"})
_DEPUTY_TOOLS = _FILE_READS | {"edit_file", "write_file", "run_command", "manage_task", "send_message"}
_BBX_RESERVED_AGENTS = frozenset({SQUAD_AGENT, DEPUTY_AGENT, RELAY_AGENT})


def _tool_paths(args: dict, cwd: str, home: Path, *, require_targets: bool = False) -> list[str]:
    paths = []
    for key, value in args.items():
        if key.replace("_", "") not in _PATH_KEYS:
            continue
        for path in value if isinstance(value, (list, tuple)) else (value,):
            if not isinstance(path, str) or require_targets and not path.strip():
                raise ValueError("Malformed tool path")
            if path:
                paths.append(absolute(path, cwd, home))
    return paths


def _valid_deputy_launch(args: Mapping, lock: SubagentLock, binding: BranchBindingLookup | None) -> bool:
    specs = args.get("Subagents", [args])
    if not isinstance(specs, list) or not specs:
        return False
    if "Subagents" in args and ("TypeName" in args or "Prompt" in args):
        return False
    for spec in specs:
        if not isinstance(spec, Mapping) or spec.get("TypeName") != DEPUTY_AGENT:
            return False
        prompt = spec.get("Prompt")
        if not isinstance(prompt, str) or not prompt.startswith("[SUBAGENT_LOCK"):
            return False
        deputy = authenticate(HostToolRequest("invoke_subagent", last_user_input=prompt.splitlines()[0])).lock
        if (not deputy or deputy.role != "deputy" or deputy.parent_branch != lock.branch
                or path_forms(deputy.repo) != path_forms(lock.repo)):
            return False
        try:
            status = _deputy_status(binding, deputy)
        except (ValueError, PermissionError):
            return False
        if not set(lock.protect).issubset(_effective_protect(deputy, status)):
            return False
    return True


def _resolve_squad_lead_shell_scope(
    segments: list[ShellCommand],
    cwd: str,
    protected: ProtectedPaths,
    lock: SubagentLock,
    status: BranchWorktreeStatus,
    frozen_gate: str,
    source: str,
) -> tuple[list[ShellCommand], str, str, BranchLeadMode] | None:
    """Resolve a branch squad lead's effective shell cwd and boundary from host cwd, leading cd, or git -C."""
    child_wt = str(status.child_wt) if status.registered is True else ""

    def resolve(commands: list[ShellCommand], target: str) -> tuple[list[ShellCommand], str, str, BranchLeadMode] | None:
        if child_wt and contained(target, child_wt):
            return commands, target, child_wt, "child_wt"
        if contained(target, lock.repo):
            return commands, target, lock.repo, "repo_readonly"
        return None

    if (
        len(segments) >= 2
        and segments[0].literal
        and not segments[0].assignments
        and not segments[0].redirects
        and segments[0].separator == "&&"
        and len(segments[0].words) == 2
        and segments[0].words[0] == "cd"
        and not segments[0].words[1].startswith("-")
    ):
        # Keep the gate's own cd so every directory change is checked inside the checkout.
        if any(seg.separator not in ("&&", "|", "(", ")", "") for seg in segments):
            return None
        if child_wt and path_forms(cwd) == path_forms(child_wt) and source.strip() == frozen_gate:
            return resolve(segments, cwd)
        target = absolute(segments[0].words[1], cwd, protected.home)
        if not protected.touches(target, git_admin=True):
            if scope := resolve(segments[1:], target):
                return scope
    if (
        len(segments) == 1
        and segments[0].literal
        and not segments[0].assignments
        and not segments[0].redirects
        and segments[0].separator == ""
        and segments[0].words
        and segments[0].words[0] == "git"
    ):
        subcommand, git_args, options = git_invocation(segments[0].words[1:])
        first = next(git_overrides(options), None)
        if first and first.directory:
            target = absolute(first.directory, cwd, protected.home)
            if not protected.touches(target, git_admin=True):
                rest_opts = (*options[:first.index], *options[first.end:])
                tail = (subcommand, *git_args) if subcommand else ()
                rewritten = replace(segments[0], words=("git", *rest_opts, *tail))
                if scope := resolve([rewritten], target):
                    return scope
    return resolve(segments, cwd)


def _squad_lead_cwd_denial(lock: SubagentLock, status: BranchWorktreeStatus, *, chained: bool) -> str:
    repo = shlex.quote(lock.repo)
    repo_command = f"`cd {repo} && ...`"
    if not chained:
        repo_command += f" or `git -C {repo} ...`"
    guidance = "For chained Git/shell commands" if chained else "For shell/Git commands"
    direct_cli = "Invoke BBX CLI directly without `cd`."
    if status.registered is True:
        child = shlex.quote(str(status.child_wt))
        child_command = f"`cd {child} && ...`"
        if not chained:
            child_command += f" or `git -C {child} ...`"
        return (
            "Command working directory is outside the bound branch or its repository. "
            f"{guidance}, use {child_command} (writable), or {repo_command} (read-only). {direct_cli}"
        )
    return (
        "Command working directory is outside the bound repository. "
        f"{guidance}, use {repo_command} (read-only). {direct_cli}"
    )


def _frozen_gate(binding: BranchBindingLookup, lock: SubagentLock) -> str:
    try:
        snapshot = binding.active_branch(Path(lock.repo), lock.branch)
        if snapshot.target_ref == parse_branch_ref(lock.branch) and snapshot.contract.gate:
            return snapshot.contract.gate.strip()
    except Exception:
        # A missing snapshot grants no runner privileges.
        return ""
    return ""


def _command_verdict(
    source: str,
    cwd: str,
    protected: ProtectedPaths,
    identity: SessionIdentity,
    binding: BranchBindingLookup | None,
    req: HostToolRequest,
    status: BranchWorktreeStatus | None,
) -> GuardVerdict:
    if not source.strip() or "\x00" in source:
        return _host_denial("Shell command is missing or malformed.", "guard:host.invalid_request")
    lock = identity.lock
    segments = split_commands(source, protected.home)
    invocation = parse_invocation(segments, cwd, protected.home)
    if invocation is not None and invocation.trusted and not invocation.prefixed:
        command = invocation.parsed
        if command is None:
            return _host_denial("Invalid BBX subcommand or arguments.", "guard:host.invalid_request")
        payload = _inline_cli_args(command, invocation.repo_operand)
        if any(protected.touches(absolute(path, cwd, protected.home)) for path in invocation.entry_paths):
            return _host_denial("BBX command touches a protected path.")
        return _bbx_verdict(command.subcommand, payload, cwd, protected, identity, binding, req, status)

    if lock is not None:
        if status is None or binding is None:
            return _host_denial("Missing branch binding.", "guard:host.branch_protect")

        gate = _frozen_gate(binding, lock)
        resolved = _resolve_squad_lead_shell_scope(segments, cwd, protected, lock, status, gate, source)
        if resolved is None:
            chained = sum(bool(segment.words) for segment in segments) > 1
            return _host_denial(_squad_lead_cwd_denial(lock, status, chained=chained), "guard:host.branch_protect")
        lead_segments, lead_cwd, boundary, mode = resolved

        frozen = (
            mode == "child_wt" and bool(gate) and path_forms(lead_cwd) == path_forms(boundary)
            and source[lead_segments[0].span[0]:].strip() == gate
        )
        check = inspect_shell(
            lead_segments, lead_cwd, protected, boundary=boundary, worker=True,
            branch_scope=_write_scope(lock, status), branch_lead_mode=mode,
            branch_base_ref=status.base_ref, frozen_gate=frozen,
        )
    else:
        check = inspect_shell(segments, cwd, protected)
    if check.denied:
        rule = "guard:host.branch_protect" if lock else "guard:host.protected_path"
        return _host_denial(check.denied, check.rule or rule)
    if check.confirm or check.ask:
        prefix = "Operation" if check.confirm else "BBX operation"
        return GuardVerdict(
            "force_ask" if check.confirm else "ask",
            _confirmation_message(f"{prefix} requires host confirmation", check.confirm_reasons or check.ask_reasons),
            rule="guard:host.confirm_command",
        )
    return GuardVerdict("allow" if lock else "abstain")


def _deputy_bbx_allowed(subcommand: str, args: Mapping, lock: SubagentLock) -> bool:
    if subcommand not in _ROLES.deputy_bbx:
        return False
    if subcommand == "exec":
        return args.get("sandbox", "readonly") == "readonly"
    if subcommand == "delegate":
        return args.get("action") in ("shrink", "escalate") and args.get("branch") == lock.branch
    return True


def _bbx_verdict(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, identity: SessionIdentity,
    binding: BranchBindingLookup | None, req: HostToolRequest, status: BranchWorktreeStatus | None,
) -> GuardVerdict:
    lock = identity.lock
    if identity.kind == "subagent":
        if subcommand not in _ROLES.host_subagent_bbx:
            return _host_denial("Host subagent cannot execute this BBX command.", "guard:host.bbx_role_denied")
        if reason := _bbx_payload_denial(subcommand, args, cwd, protected, lead=False):
            return _host_denial(reason)
        return GuardVerdict("allow")
    if subcommand == "consult":
        rule = "guard:deputy.bbx_role_denied" if lock and lock.role == "deputy" else "guard:host.bbx_role_denied"
        return _host_denial("Only an unlocked host subagent may consult.", rule)
    flag = force_ask_flag(subcommand, args)
    force = subcommand in FORCE_ASK_BBX or bool(flag)
    if lock is not None:
        if lock.role == "deputy":
            if force or not _deputy_bbx_allowed(subcommand, args, lock):
                return _host_denial("Deputy cannot execute this BBX operation.", "guard:deputy.bbx_role_denied")
        elif subcommand not in _ROLES.squad_lead_bbx or force:
            return _host_denial("The branch lock cannot execute this BBX command.", "guard:host.bbx_role_denied")
    if _reserved_branch(subcommand, args, deputy=lock is not None and lock.role == "deputy"):
        return _host_denial("Reserved delegation branch.", "guard:host.branch_protect")
    if reason := _bbx_payload_denial(subcommand, args, cwd, protected, lead=lock is not None):
        return _host_denial(reason)
    if subcommand in ("submit", "update-spec"):
        inherited = _effective_protect(lock, status) if lock and status else ()
        if denial := _inline_edit_denial(args, inherited, deputy=lock is not None and lock.role == "deputy"):
            return denial
    if lock is not None:
        if status is None:
            return _host_denial("Missing branch binding.", "guard:host.branch_protect")
        if reason := _check_branch_bbx(subcommand, args, cwd, protected, lock, binding, req, status):
            rule = "guard:deputy.binding_mismatch" if lock.role == "deputy" else "guard:host.branch_protect"
            return _host_denial(reason, rule)
        if lock.role == "squad_lead" and subcommand == "review":
            if status.registered is not True:
                return _host_denial("Missing registered branch binding.", "guard:host.branch_protect")
            if status.base_ref != MAIN_REF:
                return _host_denial("Formal review requires a main-based branch.", "guard:host.bbx_role_denied")
        if lock.role == "squad_lead" and subcommand in ("delegate", "merge-branch"):
            if not _lead_delegation_allowed(subcommand, args, lock, status, binding):
                return _host_denial("Operation requires an owned delegation.", "guard:host.bbx_role_denied")
        if subcommand == "submit" and (denial := _submit_denial(args, lock, status)):
            return denial
        return GuardVerdict("allow")
    if subcommand == "submit" and (denial := _submit_denial(args)):
        return denial
    if force or subcommand in ASK_BBX:
        label = f"bbx {subcommand} {flag}".rstrip()
        return GuardVerdict(
            "force_ask" if force else "ask", _confirmation_message("BBX operation requires host confirmation", (label,)),
            rule="guard:host.confirm_command",
        )
    if subcommand not in _ROLES.squad_lead_bbx and subcommand not in _ROLES.coordinator_extra_bbx:
        return _host_denial("Coordinator cannot execute this BBX command.", "guard:host.bbx_role_denied")
    return GuardVerdict("allow")


def _tool_write_targets(
    tool: str, targets: list[str], args: Mapping, cwd: str, home: Path,
) -> Iterator[tuple[str, bool]]:
    if tool not in _MOVE_TOOLS:
        for path in targets:
            yield path, tool in _DIRECTORY_MUTATIONS and (tool.endswith("_directory") or _is_directory(path))
        return
    if len(targets) != 2:
        raise ValueError("Move and rename require explicit source and destination paths.")
    paths = {key.replace("_", ""): value for key, value in args.items()}
    source = next((paths[key] for key in ("sourcepath", "source", "oldpath", "path") if key in paths), None)
    dest = next((paths[key] for key in ("destinationpath", "destination", "newpath", "targetpath") if key in paths), None)
    if isinstance(source, str) and isinstance(dest, str):
        pairs = [(absolute(source, cwd, home), absolute(dest, cwd, home))]
    else:
        pairs = [tuple(targets), tuple(reversed(targets))]
    for src, dst in pairs:
        subtree = tool.endswith("_directory") or _is_directory(src, missing=True)
        yield src, subtree
        if _is_directory(dst):
            dst = os.path.join(dst, os.path.basename(os.path.normpath(src)))
        yield dst, subtree or _is_directory(dst)


def _branch_tool_write_denial(
    tool: str, targets: list[tuple[str, bool]], lock: SubagentLock, status: BranchWorktreeStatus,
    protected: ProtectedPaths, scope: BranchWriteScope,
) -> GuardVerdict | None:
    outside = "guard:deputy.outside_allow" if lock.role == "deputy" else "guard:host.branch_protect"
    protect = "guard:deputy.protect" if lock.role == "deputy" else "guard:host.branch_protect"
    if not targets:
        return _host_denial("Branch edits require explicit target paths.", outside)
    child = str(status.child_wt)
    if status.registered is not True or not all(contained(path, child) for path, _ in targets):
        return _host_denial("Tool edit target is outside the registered branch worktree.", outside)
    for path, subtree in targets:
        if tool in _DIRECTORY_MUTATIONS and not path_forms(path).isdisjoint(path_forms(child)):
            return _host_denial("Directory changes must target a child of the branch checkout.", outside)
        if touches_named_slice(path) or protected.touches_slice_worktree(path):
            return _host_denial(SLICE_WORKTREE_WRITE_DENY)
        if protected.touches(path, include_ancestors=True, git_admin=True) or not contained(path, child):
            return _host_denial("Tool touches a protected path or leaves the registered branch worktree.", protect)
        reason = scope.denial(path, child, subtree=subtree)
        if reason == _OUTSIDE_ALLOW:
            return _host_denial("Tool writes outside the delegated scope.", outside)
        if reason:
            return _host_denial("Tool writes to a path protected by the branch lock.", protect)
    return None


def _relay_request(
    req: HostToolRequest, identity: SessionIdentity, branch_binding: BranchBindingLookup | None,
) -> GuardVerdict | None:
    entry = req.last_user_input.lstrip()
    if entry.startswith("{"):
        try:
            payload = load_json_strict(entry, phase="hook")
        except BbxError:
            if '"bbx_relay"' in entry:
                return GuardVerdict("deny", "Invalid relay JSON.", identity, "guard:host.relay_denied")
        else:
            if isinstance(payload, dict) and "bbx_relay" in payload:
                return relay_verdict(req, identity, branch_binding)
    return None


def _unknown_bbx_tool(req: HostToolRequest) -> bool:
    if req.tool_name == "call_mcp_tool":
        server = req.args.get("ServerName", req.args.get("serverName"))
    elif req.tool_name.startswith(MCP_TOOL_PREFIX):
        server = MCP_SERVER_KEY
    else:
        server = req.tool_name.rpartition("_" + MCP_TOOL_PREFIX)[0]
    return isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_" + MCP_SERVER_KEY))


@dataclass(frozen=True)
class _ToolContext:
    req: HostToolRequest
    identity: SessionIdentity
    binding: BranchBindingLookup | None
    status: BranchWorktreeStatus | None
    paths: ProtectedPaths
    cwd: str
    args: dict
    targets: list[str]


def _edit_tool(ctx: _ToolContext) -> GuardVerdict:
    paths, tool = ctx.paths, ctx.req.tool_name.lower()
    if any(paths.touches_slice_worktree(path) for path in ctx.targets or [ctx.cwd]):
        return _host_denial(SLICE_WORKTREE_WRITE_DENY)
    targets = list(_tool_write_targets(tool, ctx.targets, ctx.args, ctx.cwd, paths.home))
    scope = BranchWriteScope()
    if lock := ctx.identity.lock:
        try:
            scope = _write_scope(lock, ctx.status)
        except ValueError:
            rule = "guard:deputy.outside_allow" if lock.role == "deputy" else "guard:host.branch_protect"
            return _host_denial("Cannot verify branch write scope.", rule)
        denial = _branch_tool_write_denial(
            tool, targets, lock, ctx.status, paths, scope,
        )
        if denial:
            return denial
    elif tool in _MOVE_TOOLS:
        for path, _ in targets:
            if paths.touches_slice_worktree(path):
                return _host_denial(SLICE_WORKTREE_WRITE_DENY)
            if paths.touches(path, include_ancestors=True):
                return _host_denial("Tool touches a protected path.")
    if tool in _DIRECTORY_MUTATIONS:
        root = str(ctx.status.child_wt) if ctx.status else ""
        for index, (path, subtree) in enumerate(targets):
            destination = targets[index + 1][0] if tool in _MOVE_TOOLS and index % 2 == 0 else ""
            if (subtree or destination) and (reason := paths.directory_denial(
                path, root=root, scope=scope, destination=destination,
            )):
                rule = "guard:host.branch_protect"
                if scope.role == "deputy":
                    rule = "guard:deputy.outside_allow" if reason == _OUTSIDE_ALLOW else "guard:deputy.protect"
                return _host_denial(reason, rule)
    return GuardVerdict("allow")


def _shell_tool(ctx: _ToolContext) -> GuardVerdict:
    command = ctx.args.get("commandline", ctx.args.get("command_line", ctx.args.get("command", "")))
    return _command_verdict(command, ctx.cwd, ctx.paths, ctx.identity, ctx.binding, ctx.req, ctx.status)


def _invoke_specs(args: Mapping) -> Iterator[Mapping]:
    if "TypeName" in args or "Prompt" in args or "Subagents" not in args:
        yield args
    if isinstance(specs := args.get("Subagents"), list):
        for item in specs:
            if isinstance(item, Mapping):
                yield item


def _bbx_agent_launch_denial(args: Mapping, identity: SessionIdentity) -> GuardVerdict | None:
    for spec in _invoke_specs(args):
        raw_agent = spec.get("TypeName")
        agent = raw_agent.strip().lower() if isinstance(raw_agent, str) else ""
        if agent not in _BBX_RESERVED_AGENTS:
            continue
        if identity.kind != "coordinator":
            return _host_denial("Host subagents cannot invoke BBX orchestration agents.", "guard:host.subagent_role_denied")
        if agent != SQUAD_AGENT:
            return _host_denial(f"Coordinator cannot directly invoke {agent}.", "guard:host.subagent_role_denied")
        prompt = spec.get("Prompt")
        first_line = prompt.splitlines()[0] if isinstance(prompt, str) and prompt.splitlines() else ""
        lock = (
            authenticate(HostToolRequest("invoke_subagent", last_user_input=first_line)).lock
            if first_line.startswith("[SUBAGENT_LOCK")
            else None
        )
        if not lock or lock.role != "squad_lead":
            return _host_denial(
                "Launching bbx-squad-lead requires a valid [SUBAGENT_LOCK role=squad_lead ...] header.",
                "guard:host.subagent_role_denied",
            )
    return None


def _spawn_tool(req: HostToolRequest, lock: SubagentLock, binding: BranchBindingLookup | None) -> GuardVerdict:
    if lock.role == "deputy":
        return _host_denial("Deputies cannot manage subagents.", "guard:deputy.spawn_denied")
    tool = req.tool_name.lower()
    if (
        tool == "invoke_subagent" and _valid_deputy_launch(req.args, lock, binding)
        or tool == "manage_subagents" and req.args.get("Action") in ("list", "kill")
    ):
        return GuardVerdict("allow")
    return _host_denial("Invalid squad subagent operation.", "guard:host.subagent_role_denied")


_TOOL_HANDLERS = {**dict.fromkeys(_FILE_EDITS, _edit_tool), "run_command": _shell_tool}


def _dispatch(
    req: HostToolRequest, identity: SessionIdentity, binding: BranchBindingLookup | None,
    status: BranchWorktreeStatus | None,
) -> GuardVerdict:
    lock, tool = identity.lock, req.tool_name.lower()
    handler = _TOOL_HANDLERS.get(tool)
    if identity.kind == "untrusted" and (handler or tool in _SPAWN_TOOLS):
        return _host_denial("Tool requires an authenticated session.", "guard:host.untrusted")
    if tool in ("apply_patch", "applypatch"):
        return _host_denial("File patch requests require the RPC approval policy.", "guard:host.invalid_request")
    if lock and tool in _SPAWN_TOOLS:
        return _spawn_tool(req, lock, binding)
    if tool == "invoke_subagent" and identity.kind in ("coordinator", "subagent"):
        if denial := _bbx_agent_launch_denial(req.args, identity):
            return denial

    mcp = normalize_host_mcp_tool(req.tool_name, req.args)
    if mcp is not None:
        if identity.kind == "untrusted":
            return _host_denial("BBX MCP operations require the coordinator.", "guard:host.untrusted")
    elif lock and lock.role == "deputy" and tool not in _DEPUTY_TOOLS:
        return _host_denial("Tool unavailable to deputies.", "guard:deputy.tool_denied")
    elif _unknown_bbx_tool(req):
        return _host_denial("Unknown or malformed BBX MCP tool.", "guard:host.invalid_request")

    if lock and status is None and (handler or mcp is not None):
        status = _branch_status(binding, lock.repo, lock.branch)
        if status.delegation_id:
            return _host_denial("Deputy branch requires a deputy lock.", "guard:host.bbx_role_denied")
    home = resolve_host_home()
    role = "locked" if identity.kind == "untrusted" else identity.kind
    paths = ProtectedPaths.for_host(home, host_role=role)
    if role == "subagent":
        scratch = _session_scratch(req, home, require_binding=True)
        paths = replace(paths, scratch=scratch)
    base = absolute(req.cwd or req.workspace or ".", os.getcwd(), home)
    if mcp is not None:
        subcommand, values = mcp
        mcp_args_to_cli_argv(subcommand, values)
        if paths.touches(base):
            return _host_denial("BBX MCP operation touches a protected path.")
        return _bbx_verdict(subcommand, values, base, paths, identity, binding, req, status)

    args = {key.lower(): value for key, value in req.args.items()}
    cwd = absolute(args.get("cwd") or ".", base, home)
    writes = handler is _edit_tool
    targets = _tool_paths(args, cwd, home, require_targets=lock is not None and writes)
    if paths.touches(cwd, include_ancestors=writes and not targets) or any(
        paths.touches(path, include_ancestors=writes) for path in targets
    ):
        return _host_denial("Tool touches a protected path.")
    if handler:
        return handler(_ToolContext(req, identity, binding, status, paths, cwd, args, targets))
    if identity.kind != "untrusted" and (tool in _FILE_READS or lock and tool in {"send_message", "manage_task"}):
        return GuardVerdict("allow")
    return GuardVerdict("abstain")


def evaluate_host_tool(req: HostToolRequest, *, branch_binding: BranchBindingLookup | None = None) -> GuardVerdict:
    identity = authenticate(req)
    lock = identity.lock
    status = None
    if lock and lock.role == "deputy":
        try:
            status = _deputy_status(branch_binding, lock)
        except PermissionError as exc:
            return GuardVerdict("deny", str(exc), identity, "guard:deputy.revoked")
        except ValueError as exc:
            return GuardVerdict("deny", str(exc), identity, "guard:deputy.binding_mismatch")
    try:
        if relay := _relay_request(req, identity, branch_binding):
            return relay
        return replace(_dispatch(req, identity, branch_binding, status), identity=identity)
    except BbxError as exc:
        return GuardVerdict("deny", str(exc), identity, "guard:host.invalid_request")
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return GuardVerdict("deny", "Tool paths or arguments cannot be verified.", identity, "guard:host.invalid_request")
