"""Slot-2 host tool decisions based on authenticated identity and visible operands."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from functools import cache
from glob import has_magic
import os
from pathlib import Path
import shlex

from contracts.cli.cli_contract import (
    MCP_PLUGIN_SERVER_NAMES, MCP_SERVER_KEY, MCP_TOOL_PREFIX, extract_mcp_host_path_access, extract_mcp_verify_cmds,
    mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import (
    BranchBindingLookup, BranchWorktreeStatus, ExtractedBbxCommand, GuardVerdict, HostToolRequest, SessionIdentity,
    SubagentLock,
)
from contracts.primitives.json_strict import load_json_strict, loads_strict
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR
from vocab.errors import BbxError
from vocab.ids import CHILD_WORKTREES_DIR, parse_branch_ref, parse_run_id, parse_slice_id

from ._git_scan import git_invocation, git_overrides
from .bbx_command import parse_invocation
from .command_policy import ASK_BBX, FORCE_ASK_BBX, BranchLeadMode, force_ask_flag, inspect_shell
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, WORKER_READONLY_ROOTS, BranchWriteScope, ProtectedPaths, absolute, allows_path,
    authenticate, contained, expand_path, matches_protected_globs, mutation_descendants, needs_squad_binding,
    normalize_protected_globs, parse_session, path_forms, strict_child, touches_named_slice, touches_protected_globs,
    touches_review_archive, touches_worktree_root,
)
from .shell_guard import ShellCommand, split_commands
from .relay import relay_verdict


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
_ROLES = get_guard_policy().host_roles
_LEASE_COMMANDS = frozenset({"submit", "wait", "abort"})
_SQUAD_LEAD_BBX = frozenset(_ROLES.squad_lead_bbx)
_DEPUTY_BBX = frozenset(_ROLES.deputy_bbx)
_SPAWN_TOOLS = frozenset({"invoke_subagent", "define_subagent", "manage_subagents"})
_DEPUTY_TOOLS = _FILE_READS | {"edit_file", "write_file", "run_command", "manage_task", "send_message"}
_COORDINATOR_BBX = _SQUAD_LEAD_BBX.union(_ROLES.coordinator_extra_bbx)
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


def _branch_status(binding: BranchBindingLookup | None, repo: str, branch: str) -> BranchWorktreeStatus:
    try:
        status = binding.resolve_child_worktree(Path(repo), branch) if binding is not None else None
        if isinstance(status, BranchWorktreeStatus) and status.child_wt.is_absolute():
            child = status.child_wt.resolve()
            # Only managed worktrees encode the binding type in their directory layout.
            if touches_worktree_root(str(child)):
                namespace = (CHILD_WORKTREES_DIR, DELEGATION_WORKTREES_DIR)
                delegated = child.parent.parts[-2:] == namespace
                if child.parts[-2:] == namespace or delegated != bool(status.delegation_id):
                    raise ValueError("Worktree directory conflicts with the branch binding.")
            if child != child.parent and child != Path(repo).resolve():
                return status
    except Exception:
        # The injected lookup is an authorization dependency. Errors fail closed.
        pass
    raise ValueError("Branch has no verifiable worktree binding.")


def _deputy_status(binding: BranchBindingLookup | None, lock: SubagentLock) -> BranchWorktreeStatus:
    status = _branch_status(binding, lock.repo, lock.branch)
    if (
        status.registered is not True or status.delegation_id != lock.delegation_id
        or status.delegation_parent_ref != parse_branch_ref(lock.parent_branch)
    ):
        raise ValueError("Deputy lock differs from the registered delegation.")
    if (status.delegation_state != "ACTIVE" or type(status.delegation_generation) is not int
            or status.delegation_generation != lock.generation):
        raise PermissionError("Deputy delegation is no longer active at this generation.")
    return status


def _valid_deputy_launch(args: Mapping, lock: SubagentLock, binding: BranchBindingLookup | None) -> bool:
    specs = args.get("Subagents", [args])
    if not isinstance(specs, list) or not specs:
        return False
    if "Subagents" in args and ("TypeName" in args or "Prompt" in args):
        return False
    for spec in specs:
        if not isinstance(spec, Mapping) or spec.get("TypeName") != "bbx-deputy-lead":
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


def _inline_cli_args(command: ExtractedBbxCommand, repo: str) -> dict:
    args = {flag.removeprefix("--").replace("-", "_"): value for flag, value in command.options.items()}
    for key in ("slices", "patch", "protect", "allow"):
        if key in args and args[key] != "-":
            args[key] = loads_strict(args[key])
    if repo:
        args["repo"] = repo
    if command.subcommand in {"merge-main", "merge-branch"}:
        args["branch"] = command.positionals[1]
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


def _write_scope(lock: SubagentLock, status: BranchWorktreeStatus) -> BranchWriteScope:
    protect = _effective_protect(lock, status)
    if lock.role == "squad_lead":
        protect += _protect_patterns(status.active_delegation_scopes)
    return BranchWriteScope(lock.role, protect, _protect_patterns(status.allowed_scope))


def _within_scope(pattern: str, allowed: tuple[str, ...]) -> bool:
    if not has_magic(pattern):
        return allows_path(pattern, allowed)
    # Matching a glob as a literal path cannot prove containment of all its expansions.
    return pattern in allowed or "**" in allowed or any(
        outer.endswith("/**") and not has_magic(outer[:-3]) and pattern.startswith(outer[:-2])
        for outer in allowed
    )


def _submit_scopes(args: Mapping) -> Iterator[tuple[str, ...]]:
    if "slices" not in args:
        yield _protect_patterns(args.get("allow"))
        return
    slices = args["slices"]
    if not isinstance(slices, list) or not slices:
        raise ValueError("Expected inline slices.")
    for item in slices:
        spec = item.get("spec", item)
        scope = spec.get("scope") if isinstance(spec, Mapping) else None
        yield _protect_patterns(scope.get("allowed") if isinstance(scope, Mapping) else None)


def _may_overlap(left: str, right: str) -> bool:
    """Reject uncertain glob intersections without enumerating existing paths."""
    if not has_magic(left):
        return matches_protected_globs(left, (right,))
    if not has_magic(right):
        return matches_protected_globs(right, (left,))
    for a, b in zip(left.split("/"), right.split("/")):
        if "**" in (a, b):
            return True
        if not has_magic(a):
            if not matches_protected_globs(a, (b,)):
                return False
        elif not has_magic(b):
            if not matches_protected_globs(b, (a,)):
                return False
        else:
            for x, y in zip(a, b):
                if x in "*?[" or y in "*?[":
                    break
                if x != y:
                    return False
    return True


def _submit_denial(args: Mapping, lock: SubagentLock, status: BranchWorktreeStatus) -> GuardVerdict | None:
    deputy = lock.role == "deputy"
    reserved = _protect_patterns(status.active_delegation_scopes)
    if not deputy and not reserved:
        return None
    allowed = _protect_patterns(status.allowed_scope)
    forbidden = _effective_protect(lock, status) if deputy else reserved
    if deputy and not _covers_protect(forbidden, _protect_patterns(status.protect), args):
        return _host_denial("Submit must retain all protected branch globs.", "guard:deputy.protect")
    for scope in _submit_scopes(args):
        if not scope or deputy and not all(_within_scope(pattern, allowed) for pattern in scope):
            rule = "guard:deputy.outside_allow" if deputy else "guard:host.branch_protect"
            return _host_denial("Cannot verify slice writes within the available scope.", rule)
        if any(_may_overlap(pattern, other) for pattern in scope for other in forbidden):
            rule = "guard:deputy.protect" if deputy else "guard:host.branch_protect"
            return _host_denial("Slice writes overlap a protected or delegated path.", rule)
    return None


def _scope_protect(spec: Mapping) -> object:
    scope = spec.get("scope")
    return scope.get("protected") if isinstance(scope, Mapping) else None


def _covers_protect(required: tuple[str, ...], inherited: tuple[str, ...], args: Mapping) -> bool:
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
    in_scratch = any(strict_child(raw, root) for root in scratch)
    if protected.touches(raw, include_ancestors=True, write=not in_scratch, git_admin=True):
        return "BBX output touches a protected path."
    if protected.touches_slice_worktree(raw) or touches_named_slice(raw):
        return SLICE_WORKTREE_WRITE_DENY
    if status.registered is True and strict_child(raw, child):
        if not allow_child:
            return "BBX review output must be outside the branch worktree."
        scope = _write_scope(lock, status)
        if scope.outside_allow(raw, child) or touches_protected_globs(raw, child, scope.protect):
            return "BBX output touches a path protected by the branch lock."
        return ""
    if lock.role == "deputy":
        return "Deputy output must remain inside the delegated worktree."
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
        and strict_child(raw, root)
        for root in temp_roots
    ):
        return ""
    return "BBX output must target the bound branch worktree or trusted scratch space."


def _check_branch_bbx(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, lock: SubagentLock,
    binding: BranchBindingLookup | None, req: HostToolRequest, status: BranchWorktreeStatus,
) -> str:
    if args.get("slices") == "-" or args.get("patch") == "-":
        return "BBX payload must be available for branch policy inspection."
    effective = _effective_protect(lock, status)
    repo = args.get("repo")
    if repo is not None:
        allowed_repos = [lock.repo]
        if subcommand == "exec" and status.registered is True:
            allowed_repos.append(str(status.child_wt))
        if not any(path_forms(absolute(repo, cwd, protected.home)) == path_forms(root) for root in allowed_repos):
            return "BBX repository argument differs from the branch lock."
    if subcommand in _LEASE_COMMANDS or subcommand == "review":
        branch = args["branch"]
        if "/" not in branch and branch != "HEAD" and branch.casefold() != "main":
            branch = f"feat/{branch}"
        if parse_branch_ref(branch).removeprefix("refs/heads/") != lock.branch:
            return f"BBX {subcommand} targets a different branch."
        if lock.role == "squad_lead" and not _covers_protect(
            effective, _protect_patterns(status.protect), args,
        ):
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


def _lead_delegation_allowed(
    subcommand: str, args: Mapping, lock: SubagentLock, status: BranchWorktreeStatus,
    binding: BranchBindingLookup | None,
) -> bool:
    if binding is None or status.registered is not True or status.delegation_id:
        return False
    action = args.get("action") if subcommand == "delegate" else "merge-branch"
    branch = args["branch"]
    if action == "open":
        if branch != lock.branch or not _covers_protect(
            _effective_protect(lock, status), _protect_patterns(status.protect), args,
        ):
            return False
        try:
            snapshot = binding.active_branch(Path(lock.repo), lock.branch)
            return snapshot.target_ref == parse_branch_ref(lock.branch) and snapshot.contract.delegation_depth == 0
        except Exception:
            return False
    if action not in ("takeover", "abort", "merge-branch"):
        return False
    if "/" not in branch:
        branch = f"feat/{branch}"
    branch = parse_branch_ref(branch).removeprefix("refs/heads/")
    if not branch.startswith(lock.branch + "--dep-"):
        return False
    try:
        target = _branch_status(binding, lock.repo, branch)
    except ValueError:
        return False
    return (
        target.registered is True and bool(target.delegation_id)
        and target.delegation_parent_ref == parse_branch_ref(lock.branch)
        and target.delegation_state == ("ESCALATED" if action == "takeover" else "ACTIVE")
    )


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
    frozen_gate: Callable[[], list[ShellCommand]],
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
        and all(seg.separator in ("&&", "|", "") for seg in segments)
    ):
        # Keep the gate's own cd so every directory change is checked inside the checkout.
        if child_wt and path_forms(cwd) == path_forms(child_wt) and segments == frozen_gate():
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


def _confirmation_message(prefix: str, reasons: tuple[str, ...]) -> str:
    return f"{prefix} ({', '.join(reasons)})." if reasons else f"{prefix}."


def _host_denial(reason: str, rule: str = "guard:host.protected_path") -> GuardVerdict:
    if reason == SLICE_WORKTREE_WRITE_DENY:
        rule = "guard:host.slice_write"
    return GuardVerdict("deny", reason, rule=rule)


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
        return _bbx_verdict(command.subcommand, payload, cwd, protected, lock, binding, req, status)

    if lock is not None:
        if status is None or binding is None:
            return _host_denial("Missing branch binding.", "guard:host.branch_protect")

        @cache
        def frozen_gate() -> list[ShellCommand]:
            # Resolve the frozen command at most once per tool request.
            try:
                snapshot = binding.active_branch(Path(lock.repo), lock.branch)
                if snapshot.target_ref == parse_branch_ref(lock.branch) and snapshot.contract.gate:
                    return split_commands(snapshot.contract.gate, protected.home)
            except Exception:
                return []
            return []

        resolved = _resolve_squad_lead_shell_scope(segments, cwd, protected, lock, status, frozen_gate)
        if resolved is None:
            chained = sum(bool(segment.words) for segment in segments) > 1
            return _host_denial(_squad_lead_cwd_denial(lock, status, chained=chained), "guard:host.branch_protect")
        lead_segments, lead_cwd, boundary, mode = resolved

        def matches_gate(segment: ShellCommand, command_cwd: str) -> bool:
            gate = frozen_gate()
            if gate == lead_segments:
                return path_forms(lead_cwd) == path_forms(boundary)
            return gate == [replace(segment, separator="")] and path_forms(command_cwd) == path_forms(boundary)

        check = inspect_shell(
            lead_segments, lead_cwd, protected, boundary=boundary, worker=True,
            branch_scope=_write_scope(lock, status), branch_lead_mode=mode,
            branch_base_ref=status.base_ref, branch_gate=matches_gate,
        )
    else:
        check = inspect_shell(segments, cwd, protected, source=source)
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
    if subcommand not in _DEPUTY_BBX:
        return False
    if subcommand == "exec":
        return args.get("sandbox", "readonly") == "readonly"
    if subcommand == "delegate":
        return args.get("action") in ("shrink", "escalate") and args.get("branch") == lock.branch
    return True


def _bbx_verdict(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, lock: SubagentLock | None,
    binding: BranchBindingLookup | None, req: HostToolRequest, status: BranchWorktreeStatus | None,
) -> GuardVerdict:
    flag = force_ask_flag(subcommand, args)
    force = subcommand in FORCE_ASK_BBX or bool(flag)
    if lock is not None:
        if lock.role == "deputy":
            if force or not _deputy_bbx_allowed(subcommand, args, lock):
                return _host_denial("Deputy cannot execute this BBX operation.", "guard:deputy.bbx_role_denied")
        elif subcommand not in _SQUAD_LEAD_BBX or force:
            return _host_denial("The branch lock cannot execute this BBX command.", "guard:host.bbx_role_denied")
    if reason := _bbx_payload_denial(subcommand, args, cwd, protected, lead=lock is not None):
        return _host_denial(reason)
    if lock is not None:
        if status is None:
            return _host_denial("Missing branch binding.", "guard:host.branch_protect")
        if reason := _check_branch_bbx(subcommand, args, cwd, protected, lock, binding, req, status):
            rule = "guard:deputy.binding_mismatch" if lock.role == "deputy" else "guard:host.branch_protect"
            return _host_denial(reason, rule)
        if lock.role == "squad_lead" and subcommand in ("delegate", "merge-branch"):
            if not _lead_delegation_allowed(subcommand, args, lock, status, binding):
                return _host_denial("Operation requires an owned delegation.", "guard:host.bbx_role_denied")
        if subcommand == "submit" and (denial := _submit_denial(args, lock, status)):
            return denial
        return GuardVerdict("allow")
    if force or subcommand in ASK_BBX:
        label = f"bbx {subcommand} {flag}".rstrip()
        return GuardVerdict(
            "force_ask" if force else "ask", _confirmation_message("BBX operation requires host confirmation", (label,)),
            rule="guard:host.confirm_command",
        )
    if subcommand not in _COORDINATOR_BBX:
        return _host_denial("Coordinator cannot execute this BBX command.", "guard:host.bbx_role_denied")
    return GuardVerdict("allow")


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
) -> GuardVerdict | None:
    outside = "guard:deputy.outside_allow" if lock.role == "deputy" else "guard:host.branch_protect"
    protect = "guard:deputy.protect" if lock.role == "deputy" else "guard:host.branch_protect"
    if not targets:
        return _host_denial("Branch edits require explicit target paths.", outside)
    child = str(status.child_wt)
    scope = _write_scope(lock, status)
    if status.registered is not True or not all(contained(path, child) for path in targets):
        return _host_denial("Tool edit target is outside the registered branch worktree.", outside)
    for path in _branch_tool_targets(tool, targets, args, cwd, protected.home):
        if tool in _DIRECTORY_MUTATIONS and not path_forms(path).isdisjoint(path_forms(child)):
            return _host_denial("Directory changes must target a child of the branch checkout.", outside)
        if touches_named_slice(path) or protected.touches_slice_worktree(path):
            return _host_denial(SLICE_WORKTREE_WRITE_DENY)
        if protected.touches(path, include_ancestors=True, git_admin=True) or not contained(path, child):
            return _host_denial("Tool touches a protected path or leaves the registered branch worktree.", protect)
        if scope.outside_allow(path, child):
            return _host_denial("Tool writes outside the delegated scope.", outside)
        if touches_protected_globs(path, child, scope.protect):
            return _host_denial("Tool writes to a path protected by the branch lock.", protect)
    return None


def evaluate_host_tool(req: HostToolRequest, *, branch_binding: BranchBindingLookup | None = None) -> GuardVerdict:
    identity = parse_session(req)
    lock = identity.lock
    deputy = lock is not None and lock.role == "deputy"
    status = None
    if deputy:
        try:
            status = _deputy_status(branch_binding, lock)
        except PermissionError as exc:
            return GuardVerdict("deny", str(exc), identity, "guard:deputy.revoked")
        except ValueError as exc:
            return GuardVerdict("deny", str(exc), identity, "guard:deputy.binding_mismatch")
    elif needs_squad_binding(lock):
        try:
            status = _branch_status(branch_binding, lock.repo, lock.branch)
        except ValueError as exc:
            return GuardVerdict("deny", str(exc), identity, "guard:host.untrusted")
        if status.registered is not True or status.delegation_id != "":
            return GuardVerdict(
                "deny", "Squad lock requires a registered ordinary branch.", identity, "guard:host.bbx_role_denied",
            )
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
    coordinator = identity.kind == "coordinator"
    lead = lock is not None
    tool = req.tool_name.lower()
    writes = tool in _FILE_EDITS
    shell = tool == "run_command"
    if identity.kind == "untrusted" and (writes or shell or tool in _SPAWN_TOOLS):
        return GuardVerdict("deny", "Tool requires an authenticated session.", identity, "guard:host.untrusted")
    if deputy and tool in _SPAWN_TOOLS:
        return GuardVerdict("deny", "Deputies cannot manage subagents.", identity, "guard:deputy.spawn_denied")
    if tool in ("apply_patch", "applypatch"):
        return GuardVerdict(
            "deny", "File patch requests require the RPC approval policy.", identity, "guard:host.invalid_request",
        )

    try:
        if lock is not None and tool in _SPAWN_TOOLS:
            if (
                tool == "invoke_subagent" and _valid_deputy_launch(req.args, lock, branch_binding)
                or tool == "manage_subagents" and req.args.get("Action") in ("list", "kill")
            ):
                return GuardVerdict("allow", identity=identity)
            return GuardVerdict("deny", "Invalid squad subagent operation.", identity, "guard:host.subagent_role_denied")
        mcp = normalize_host_mcp_tool(req.tool_name, req.args)
        if mcp is not None and not (coordinator or lead):
            return GuardVerdict("deny", "BBX MCP operations require the coordinator.", identity, "guard:host.untrusted")
        if mcp is None:
            if deputy and tool not in _DEPUTY_TOOLS:
                return GuardVerdict("deny", "Tool unavailable to deputies.", identity, "guard:deputy.tool_denied")
            if req.tool_name == "call_mcp_tool":
                server = req.args.get("ServerName", req.args.get("serverName"))
            elif req.tool_name.startswith(MCP_TOOL_PREFIX):
                server = MCP_SERVER_KEY
            else:
                server = req.tool_name.rpartition("_" + MCP_TOOL_PREFIX)[0]
            if isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_" + MCP_SERVER_KEY)):
                return GuardVerdict("deny", "Unknown or malformed BBX MCP tool.", identity, "guard:host.invalid_request")

        if lock is not None and status is None and (shell or writes or mcp is not None):
            status = _branch_status(branch_binding, lock.repo, lock.branch)
            if status.delegation_id:
                return GuardVerdict("deny", "Deputy branch requires a deputy lock.", identity, "guard:host.bbx_role_denied")
        home = Path.home()
        protected = ProtectedPaths.for_host(home, coordinator=coordinator, protect_slice_worktrees=coordinator or lead)
        base = absolute(req.cwd or req.workspace or ".", os.getcwd(), home)
        if mcp is not None:
            subcommand, mcp_args = mcp
            mcp_args_to_cli_argv(subcommand, mcp_args)
            if protected.touches(base):
                return GuardVerdict(
                    "deny", "BBX MCP operation touches a protected path.", identity, "guard:host.protected_path",
                )
            verdict = _bbx_verdict(subcommand, mcp_args, base, protected, lock, branch_binding, req, status)
            return replace(verdict, identity=identity)

        args = {key.lower(): value for key, value in req.args.items()}
        cwd = absolute(args.get("cwd") or ".", base, home)
        targets = _tool_paths(args, cwd, home, require_targets=lead and writes)
        if protected.touches(cwd, include_ancestors=writes and not targets) or any(
            protected.touches(path, include_ancestors=writes) for path in targets
        ):
            return GuardVerdict("deny", "Tool touches a protected path.", identity, "guard:host.protected_path")
        if writes and any(protected.touches_slice_worktree(path) for path in targets or [cwd]):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity, "guard:host.slice_write")
        if tool in _DIRECTORY_MUTATIONS and any(protected.contains_slice_worktrees(path) for path in targets):
            return GuardVerdict("deny", SLICE_WORKTREE_WRITE_DENY, identity, "guard:host.slice_write")
        if lock is not None and status is not None and writes:
            if denial := _branch_tool_write_denial(tool, targets, args, cwd, lock, status, protected):
                return replace(denial, identity=identity)
        if shell:
            command = args.get("commandline", args.get("command_line", args.get("command", "")))
            verdict = _command_verdict(command, cwd, protected, identity, branch_binding, req, status)
            return replace(verdict, identity=identity)
    except BbxError as exc:
        return GuardVerdict("deny", str(exc), identity, "guard:host.invalid_request")
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return GuardVerdict("deny", "Tool paths or arguments cannot be verified.", identity, "guard:host.invalid_request")
    if identity.kind != "untrusted" and (writes or tool in _FILE_READS or lead and tool in {"send_message", "manage_task"}):
        return GuardVerdict("allow", identity=identity)
    return GuardVerdict("abstain", identity=identity)
