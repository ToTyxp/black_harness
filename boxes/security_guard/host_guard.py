"""Slot-2 host tool decisions based on authenticated identity and visible operands."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex

from contracts.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_SERVER_KEY, extract_mcp_host_path_access, extract_mcp_verify_cmds,
    mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.guard_contract import (
    BranchBindingLookup, BranchWorktreeStatus, ExtractedBbxCommand, GuardVerdict, HostToolRequest,
    SessionIdentity, SubagentLock, VerdictAction,
)
from vocab.errors import BbxError
from vocab.ids import CHILD_WORKTREES_DIR, parse_branch_ref, parse_run_id, parse_slice_id

from .bbx_command import BbxInvocation, parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, BranchLeadMode, _GIT_SAFE_OPTIONS, inspect_shell
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, WORKER_READONLY_ROOTS, ProtectedPaths, absolute, authenticate, contained,
    expand_path, mutation_descendants, normalize_protected_globs, path_forms, touches_named_slice,
    touches_protected_globs, touches_review_archive, touches_worktree_root,
)
from .shell_guard import ShellCommand, git_invocation, split_commands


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
_BOUND_COMMANDS = frozenset({"run", "reverify", "recast"})
_READ_BBX = frozenset({"help", "status", "gc"})
_SQUAD_LEAD_BBX = _READ_BBX | _BOUND_COMMANDS | {"work", "review", "land-batch", "exec", "update-spec"}
_COORDINATOR_BBX = _SQUAD_LEAD_BBX | {"branch"}
_BRANCH_RUN_COMMANDS = _BOUND_COMMANDS | {"land-batch", "update-spec"}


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


def _locked_bbx(
    invocation: BbxInvocation,
    identity: SessionIdentity,
    cwd: str,
    home: Path,
) -> str:
    command = invocation.parsed
    lock = identity.lock
    if lock is None or command is None or not invocation.trusted or invocation.prefixed:
        return "Locked BBX execution requires a trusted direct invocation."
    if command.subcommand == "gc" and "--apply" in command.options:
        return "Applying Git cleanup requires the coordinator."
    if command.subcommand not in _READ_BBX:
        return "The locked role cannot execute this BBX command."
    if invocation.repo_operand and (
        not lock.repo or path_forms(absolute(invocation.repo_operand, cwd, home)) != path_forms(lock.repo)
    ):
        return "BBX repository argument differs from the lock."
    if any(not contained(absolute(path, cwd, home), lock.wt) for path in invocation.file_operands):
        return "BBX file argument is outside the locked worktree."
    return ""


def _branch_status(binding: BranchBindingLookup | None, lock: SubagentLock) -> BranchWorktreeStatus:
    try:
        status = binding.resolve_child_worktree(Path(lock.repo), lock.branch) if binding is not None else None
        if isinstance(status, BranchWorktreeStatus) and status.child_wt.is_absolute():
            child = status.child_wt.resolve()
            if child != child.parent and child != Path(lock.repo).resolve():
                return status
    except Exception:
        # The injected lookup is an authorization dependency. Errors fail closed.
        pass
    raise ValueError("Branch has no verifiable worktree binding.")


def _inline_cli_args(command: ExtractedBbxCommand, repo: str) -> dict:
    args = {flag.removeprefix("--").replace("-", "_"): value for flag, value in command.options.items()}
    for key in ("slices", "patch", "protect"):
        if key in args and args[key] != "-":
            args[key] = json.loads(args[key])
    if repo:
        args["repo"] = repo
    if command.subcommand in _BRANCH_RUN_COMMANDS | {"status"}:
        args.update(zip(("run_id", "slice_id"), command.positionals[1:]))
    return args


def _protect_patterns(patterns: object) -> tuple[str, ...]:
    if patterns is None:
        return ()
    if not isinstance(patterns, (list, tuple)) or any(not isinstance(pattern, str) for pattern in patterns):
        raise ValueError("Expected protected path globs.")
    return normalize_protected_globs(patterns)


def _effective_protect(lock: SubagentLock, status: BranchWorktreeStatus) -> tuple[str, ...]:
    return normalize_protected_globs((*lock.protect, *status.protect))


def _scope_protect(spec: Mapping) -> object:
    scope = spec.get("scope")
    return scope.get("protected") if isinstance(scope, Mapping) else None


def _work_covers_protect(required: tuple[str, ...], inherited: tuple[str, ...], args: Mapping) -> bool:
    covered = set(inherited) | set(_protect_patterns(args.get("protect")))
    missing = set(required) - covered
    if not missing:
        return True
    slices = args.get("slices")
    return isinstance(slices, list) and bool(slices) and all(
        isinstance(spec := item.get("spec", item), Mapping) and missing.issubset(_protect_patterns(_scope_protect(spec)))
        for item in slices
    )


def _session_scratch(req: HostToolRequest, home: Path) -> tuple[str, ...]:
    brain = Path(expand_path(WORKER_READONLY_ROOTS[0], home))
    sessions = set()
    if req.conversation_id and Path(req.conversation_id).parts == (req.conversation_id,) and (
        req.conversation_id not in {".", ".."} and not req.conversation_id.startswith(".")
    ):
        sessions.add(brain / req.conversation_id)
    if req.transcript_path and contained(req.transcript_path, str(brain)):
        relative = Path(os.path.abspath(req.transcript_path)).relative_to(brain)
        if len(relative.parts) > 1 and not relative.parts[0].startswith("."):
            sessions.add(brain / relative.parts[0])
    return tuple(
        str(scratch) for session in sessions
        if session.is_dir() and not session.is_symlink()
        and not (scratch := session / "scratch").is_symlink()
        and contained(str(scratch), str(brain))
    )


def _exec_out_denial(
    output: str, lock: SubagentLock, status: BranchWorktreeStatus, req: HostToolRequest, cwd: str,
    protected: ProtectedPaths, *, allow_child: bool = True,
) -> str:
    if not output.strip():
        return "BBX output requires an explicit file path."
    raw = absolute(output, cwd, protected.home)
    child = str(status.child_wt)
    scratch = _session_scratch(req, protected.home)
    in_scratch = any(contained(raw, root) and path_forms(raw).isdisjoint(path_forms(root)) for root in scratch)
    if protected.touches(raw, include_ancestors=True, write=not in_scratch, git_admin=True):
        return "BBX output touches a protected path."
    if protected.touches_slice_worktree(raw) or touches_named_slice(raw):
        return SLICE_WORKTREE_WRITE_DENY
    if status.registered is True and contained(raw, child) and path_forms(raw).isdisjoint(path_forms(child)):
        if not allow_child:
            return "BBX review output must be outside the branch worktree."
        if touches_protected_globs(raw, child, _effective_protect(lock, status)):
            return "BBX output touches a path protected by the branch lock."
        return ""
    if (
        touches_protected_globs(raw, lock.repo, ("**",))
        or status.child_wt.parent.name == CHILD_WORKTREES_DIR
        and touches_protected_globs(raw, str(status.child_wt.parent), ("**",))
        or touches_worktree_root(raw)
    ):
        return "BBX output is outside the bound branch worktree."
    temp_roots = ("/tmp", "/private/tmp", os.environ.get("TMPDIR", ""))
    if in_scratch or any(
        os.path.isabs(root) and os.path.realpath(root) != os.sep
        and contained(raw, root) and path_forms(raw).isdisjoint(path_forms(root))
        for root in temp_roots
    ):
        return ""
    return "BBX output must target the bound branch worktree or trusted scratch space."


def _check_squad_lead_bbx(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, lock: SubagentLock,
    binding: BranchBindingLookup | None, req: HostToolRequest,
) -> str:
    if subcommand not in _SQUAD_LEAD_BBX or subcommand == "gc" and "apply" in args:
        return "The branch lock cannot execute this BBX command."
    if args.get("slices") == "-" or args.get("patch") == "-":
        return "BBX payload must be available for branch policy inspection."
    status = _branch_status(binding, lock)
    effective = _effective_protect(lock, status)
    repo = args.get("repo")
    if repo is not None:
        allowed_repos = [lock.repo]
        if subcommand == "exec" and status.registered is True:
            allowed_repos.append(str(status.child_wt))
        if not any(path_forms(absolute(repo, cwd, protected.home)) == path_forms(root) for root in allowed_repos):
            return "BBX repository argument differs from the branch lock."
    if subcommand in {"work", "review"}:
        branch = args["branch"]
        if "/" not in branch and branch != "HEAD" and branch.casefold() != "main":
            branch = f"feat/{branch}"
        if parse_branch_ref(branch).removeprefix("refs/heads/") != lock.branch:
            return f"BBX {subcommand} targets a different branch."
        if not _work_covers_protect(effective, _protect_patterns(status.protect), args):
            return f"BBX {subcommand} must retain all protected branch globs."
    if subcommand in {"exec", "review"} and "out" in args:
        return _exec_out_denial(args["out"], lock, status, req, cwd, protected, allow_child=subcommand == "exec")
    if subcommand in _BRANCH_RUN_COMMANDS or subcommand == "status" and args.get("run_id"):
        try:
            run_id = parse_run_id(args.get("run_id"))
            slice_id = parse_slice_id(args["slice_id"]) if args.get("slice_id") else None
            required = effective
            if subcommand == "status":
                required = ()
            elif subcommand == "land-batch":
                # OCC checks the live snapshot globs against the commits at publication.
                required = lock.protect
            lookup = (Path(lock.repo), run_id, lock.branch, required)
            if subcommand == "update-spec":
                if binding.run_matches_branch(*lookup, slice_patch=(slice_id, args["patch"])) is not True:
                    return "BBX scope patch must retain all protected branch globs for the bound run."
            elif binding.run_matches_branch(*lookup) is not True:
                return "BBX run is outside the bound branch or lacks its protected globs."
        except Exception:
            return "BBX run binding cannot be verified."
    return ""


def validate_verify_command(command: str, cwd: str) -> str | None:
    """Apply the worker shell policy to a verification command without executing it."""
    try:
        if not command.strip() or "\x00" in command:
            return "Verification command is missing or malformed."
        home = Path.home()
        location = absolute(cwd or ".", os.getcwd(), home)
        paths = replace(ProtectedPaths.for_host(home, coordinator=False), checkout=location)
        segments = split_commands(command, home)
        if not any(segment.words or segment.redirects for segment in segments):
            return "Verification command is missing or malformed."
        check = inspect_shell(segments, location, paths, worker=True)
        if check.denied or check.confirm or check.ask:
            return check.denied or "Verification command requires host confirmation."
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return "Verification command cannot be verified."
    return None


def _bbx_path_denial(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, *,
    child_wt: Path | None = None, lead: bool = False, review_archive: bool = False,
) -> str:
    raw_repo = args.get("repo")
    repo = absolute(raw_repo, cwd, protected.home) if raw_repo else None
    if repo and protected.touches(repo, include_ancestors=True, write=subcommand not in {"exec", "status"}):
        return "BBX repository contains a protected path."
    files = {key: value for key, value in args.items() if key != "repo"}
    for operand, write in extract_mcp_host_path_access(subcommand, files):
        path = absolute(operand, cwd, protected.home)
        if write and protected.touches_slice_worktree(path):
            return SLICE_WORKTREE_WRITE_DENY
        if write and touches_review_archive(path) and not (subcommand == "review" and review_archive):
            return "BBX review archives are reserved for review publication."
        if not operand.strip() or (not (write and lead) and
                protected.touches(path, include_ancestors=write, git_admin=True)):
            return "BBX file operand touches a protected or invalid path."
        if not write and (touches_worktree_root(path) or touches_named_slice(path)):
            return "BBX input files must be outside branch and slice worktrees."
        if write and subcommand == "review" and (
            touches_worktree_root(path) or touches_named_slice(path)
            or child_wt is not None and touches_protected_globs(path, str(child_wt), ("**",))
        ):
            return "BBX review output must be outside the branch worktree."
    return ""


def validate_bbx_paths(
    subcommand: str, args: Mapping, cwd: str, *, child_wt: Path | None = None, review_archive: bool = False,
) -> str | None:
    """Apply the host path policy to direct CLI operands before consuming them."""
    try:
        paths = ProtectedPaths.for_host(Path.home(), coordinator=True)
        return _bbx_path_denial(
            subcommand, args, cwd, paths, child_wt=child_wt, review_archive=review_archive,
        ) or None
    except (OSError, RuntimeError, TypeError, ValueError):
        return "BBX file operands cannot be verified."


def _bbx_payload_denial(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, *, lead: bool,
) -> str:
    if reason := _bbx_path_denial(subcommand, args, cwd, protected, lead=lead):
        return reason
    repo = absolute(args["repo"], cwd, protected.home) if args.get("repo") else cwd
    if any(validate_verify_command(command, repo) for command in extract_mcp_verify_cmds(subcommand, args)):
        return "BBX verification command is disallowed."
    return ""


def _resolve_squad_lead_shell_scope(
    segments: list[ShellCommand],
    cwd: str,
    protected: ProtectedPaths,
    lock: SubagentLock,
    status: BranchWorktreeStatus,
) -> tuple[list[ShellCommand], str, str, BranchLeadMode] | None:
    """Resolve a branch squad lead's effective shell cwd and boundary from host cwd, leading cd, or git -C."""
    child_wt = str(status.child_wt) if status.registered is True else ""
    if (
        len(segments) >= 2
        and segments[0].literal
        and not segments[0].assignments
        and not segments[0].redirects
        and segments[0].separator == "&&"
        and len(segments[0].words) == 2
        and segments[0].words[0] == "cd"
        and not segments[0].words[1].startswith("-")
        and all(seg.separator in ("&&", "|", "") for seg in segments)
    ):
        target = absolute(segments[0].words[1], cwd, protected.home)
        if not protected.touches(target, git_admin=True):
            if child_wt and contained(target, child_wt):
                return segments[1:], target, child_wt, "child_wt"
            if contained(target, lock.repo):
                return segments[1:], target, lock.repo, "repo_readonly"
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
        idx = 0
        while idx < len(options):
            option = options[idx]
            if option == "-C":
                if idx + 1 < len(options) and options[idx + 1]:
                    target = absolute(options[idx + 1], cwd, protected.home)
                    if not protected.touches(target, git_admin=True):
                        rest_opts = (*options[:idx], *options[idx + 2:])
                        tail = (subcommand, *git_args) if subcommand else ()
                        rewritten = replace(segments[0], words=("git", *rest_opts, *tail))
                        if child_wt and contained(target, child_wt):
                            return [rewritten], target, child_wt, "child_wt"
                        if contained(target, lock.repo):
                            return [rewritten], target, lock.repo, "repo_readonly"
                break
            if option in _GIT_SAFE_OPTIONS:
                idx += 1
            else:
                break
    if child_wt and contained(cwd, child_wt):
        return segments, cwd, child_wt, "child_wt"
    if contained(cwd, lock.repo):
        return segments, cwd, lock.repo, "repo_readonly"
    return None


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


def _confirmation_message(prefix: str, reasons: tuple[str, ...]) -> str:
    return f"{prefix} ({', '.join(reasons)})." if reasons else f"{prefix}."


def _command_verdict(
    source: str,
    cwd: str,
    protected: ProtectedPaths,
    identity: SessionIdentity,
    binding: BranchBindingLookup | None,
    req: HostToolRequest,
) -> tuple[VerdictAction, str]:
    if not source.strip() or "\x00" in source:
        return "deny", "Shell command is missing or malformed."
    lock = identity.lock
    lead = lock is not None and lock.role == "squad_lead"
    if lock is not None and not lead and not contained(cwd, lock.wt):
        return "deny", "Command working directory is outside the locked worktree."
    segments = split_commands(source, protected.home)
    invocation = parse_invocation(segments, cwd, protected.home)
    if invocation is not None and invocation.trusted and not invocation.prefixed:
        command = invocation.parsed
        if command is None:
            return "deny", "Invalid BBX subcommand or arguments."
        payload = _inline_cli_args(command, invocation.repo_operand)
        if any(protected.touches(absolute(path, cwd, protected.home)) for path in invocation.entry_paths):
            return "deny", "BBX command touches a protected path."
        subcommand = command.subcommand
        if reason := _bbx_payload_denial(subcommand, payload, cwd, protected, lead=lead):
            return "deny", reason
        if lead:
            reason = _check_squad_lead_bbx(subcommand, payload, cwd, protected, lock, binding, req)
            return ("deny", reason) if reason else ("allow", "")
        if lock is not None:
            reason = _locked_bbx(invocation, identity, cwd, protected.home)
            return ("deny", reason) if reason else ("allow", "")
        if subcommand in FORCE_ASK_BBX or (subcommand == "gc" and "--apply" in command.options):
            label = "bbx gc --apply" if subcommand == "gc" else f"bbx {subcommand}"
            return "force_ask", _confirmation_message("BBX operation requires host confirmation", (label,))
        if subcommand in ASK_BBX:
            return "ask", _confirmation_message("BBX operation requires host confirmation", (f"bbx {subcommand}",))
        if subcommand in _COORDINATOR_BBX:
            return "allow", ""

    if lead:
        status = _branch_status(binding, lock)
        resolved = _resolve_squad_lead_shell_scope(segments, cwd, protected, lock, status)
        if resolved is None:
            chained = sum(bool(segment.words) for segment in segments) > 1
            return "deny", _squad_lead_cwd_denial(lock, status, chained=chained)
        lead_segments, lead_cwd, boundary, mode = resolved
        check = inspect_shell(
            lead_segments, lead_cwd, protected, boundary=boundary, worker=True,
            protected_globs=_effective_protect(lock, status) if mode == "child_wt" else (), branch_lead_mode=mode,
        )
    else:
        check = inspect_shell(
            segments, cwd, protected, source=source,
            boundary=lock.wt if lock is not None else "", worker=lock is not None,
        )
    if check.denied:
        return "deny", check.denied
    if check.confirm:
        return "force_ask", _confirmation_message("Operation requires host confirmation", check.confirm_reasons)
    if check.ask:
        return "ask", _confirmation_message("BBX operation requires host confirmation", check.ask_reasons)
    return ("allow", "") if lock is not None else ("abstain", "")


def _mcp_verdict(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, identity: SessionIdentity,
    binding: BranchBindingLookup | None, req: HostToolRequest,
) -> GuardVerdict:
    mcp_args_to_cli_argv(subcommand, args)
    lock = identity.lock
    lead = lock is not None and lock.role == "squad_lead"
    if protected.touches(cwd):
        return GuardVerdict("deny", "BBX MCP operation touches a protected path.", identity)
    if reason := _bbx_payload_denial(subcommand, args, cwd, protected, lead=lead):
        return GuardVerdict("deny", reason, identity)
    if lead:
        reason = _check_squad_lead_bbx(subcommand, args, cwd, protected, lock, binding, req)
        return GuardVerdict("deny" if reason else "allow", reason, identity)
    if subcommand in FORCE_ASK_BBX:
        return GuardVerdict("force_ask", _confirmation_message("BBX operation requires host confirmation", (f"bbx {subcommand}",)), identity)
    if subcommand in ASK_BBX:
        return GuardVerdict("ask", _confirmation_message("BBX operation requires host confirmation", (f"bbx {subcommand}",)), identity)
    return GuardVerdict("allow", identity=identity)


def _branch_tool_targets(
    tool: str, targets: list[str], args: Mapping, cwd: str, home: Path,
) -> Iterator[str]:
    yield from targets
    if tool in _DIRECTORY_MUTATIONS:
        for target in targets:
            yield from mutation_descendants(target)
    if tool not in _MOVE_TOOLS:
        return
    paths = {key.replace("_", ""): value for key, value in args.items()}
    source = next((paths[key] for key in ("sourcepath", "source", "oldpath", "path") if key in paths), None)
    dest = next((paths[key] for key in ("destinationpath", "destination", "newpath", "targetpath") if key in paths), None)
    if isinstance(source, str) and isinstance(dest, str):
        pairs = [(absolute(source, cwd, home), absolute(dest, cwd, home))]
    elif len(targets) == 2:
        pairs = [tuple(targets), tuple(reversed(targets))]
    else:
        raise ValueError("Move and rename require explicit source and destination paths.")
    for src, dst in pairs:
        projected = [dst]
        if os.path.isdir(dst):
            projected.append(os.path.join(dst, os.path.basename(os.path.normpath(src))))
        yield from projected
        for path in mutation_descendants(src):
            yield from (os.path.join(target, os.path.relpath(path, src)) for target in projected)


def _branch_tool_write_denial(
    tool: str, targets: list[str], args: Mapping, cwd: str, lock: SubagentLock, status: BranchWorktreeStatus,
    protected: ProtectedPaths,
) -> str:
    if not targets:
        return "Branch edits require explicit target paths."
    child = str(status.child_wt)
    if status.registered is not True or not all(contained(path, child) for path in targets):
        return "Tool edit target is outside the registered branch worktree."
    for path in _branch_tool_targets(tool, targets, args, cwd, protected.home):
        if tool in _DIRECTORY_MUTATIONS and not path_forms(path).isdisjoint(path_forms(child)):
            return "Directory changes must target a child of the branch checkout."
        if touches_named_slice(path) or protected.touches_slice_worktree(path):
            return SLICE_WORKTREE_WRITE_DENY
        if protected.touches(path, include_ancestors=True, git_admin=True) or not contained(path, child):
            return "Tool touches a protected path or leaves the registered branch worktree."
        if touches_protected_globs(path, child, _effective_protect(lock, status)):
            return "Tool writes to a path protected by the branch lock."
    return ""


def evaluate_host_tool(req: HostToolRequest, *, branch_binding: BranchBindingLookup | None = None) -> GuardVerdict:
    identity = authenticate(req)
    coordinator = identity.kind == "coordinator"
    lock = identity.lock
    lead = lock is not None and lock.role == "squad_lead"
    tool = req.tool_name.lower()
    writes = tool in _FILE_EDITS
    shell = tool == "run_command"
    if identity.kind == "untrusted" and (writes or shell):
        return GuardVerdict("deny", "Tool requires an authenticated session.", identity)
    if tool in ("apply_patch", "applypatch"):
        return GuardVerdict("deny", "File patch requests require the RPC approval policy.", identity)

    try:
        mcp = normalize_host_mcp_tool(req.tool_name, req.args)
        if mcp is not None and not (coordinator or lead):
            return GuardVerdict("deny", "BBX MCP operations require the coordinator.", identity)
        if mcp is None and req.tool_name == "call_mcp_tool":
            server = req.args.get("ServerName", req.args.get("serverName"))
            if isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_" + MCP_SERVER_KEY)):
                return GuardVerdict("deny", "Unknown or malformed BBX MCP tool.", identity)

        home = Path.home()
        protected = ProtectedPaths.for_host(home, coordinator=coordinator, protect_slice_worktrees=coordinator or lead)
        base = absolute(req.cwd or req.workspace or ".", os.getcwd(), home)
        if mcp is not None:
            subcommand, mcp_args = mcp
            return _mcp_verdict(subcommand, mcp_args, base, protected, identity, branch_binding, req)

        args = {key.lower(): value for key, value in req.args.items()}
        cwd = absolute(args.get("cwd") or ".", base, home)
        targets = _tool_paths(args, cwd, home, require_targets=lead and writes)
        if protected.touches(cwd, include_ancestors=writes and not targets) or any(
            protected.touches(path, include_ancestors=writes) for path in targets
        ):
            return GuardVerdict("deny", "Tool touches a protected path.", identity)
        if writes and any(protected.touches_slice_worktree(path) for path in targets or [cwd]):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity)
        if tool in _DIRECTORY_MUTATIONS and any(protected.contains_slice_worktrees(path) for path in targets):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity)
        if lead and writes:
            status = _branch_status(branch_binding, lock)
            if reason := _branch_tool_write_denial(tool, targets, args, cwd, lock, status, protected):
                return GuardVerdict("deny", reason, identity)
        elif lock is not None and writes:
            if (
                not all(contained(path, lock.wt) for path in targets or [cwd])
                or args.get("cwd") and not contained(cwd, lock.wt)
            ):
                return GuardVerdict("deny", "Tool edit target is outside the locked worktree.", identity)
        if shell:
            command = args.get("commandline", args.get("command_line", args.get("command", "")))
            action, reason = _command_verdict(command, cwd, protected, identity, branch_binding, req)
            return GuardVerdict(action, reason, identity)
    except BbxError as exc:
        return GuardVerdict("deny", str(exc), identity)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return GuardVerdict("deny", "Tool paths or arguments cannot be verified.", identity)
    if identity.kind != "untrusted" and (writes or tool in _FILE_READS):
        return GuardVerdict("allow", identity=identity)
    return GuardVerdict("abstain", identity=identity)
