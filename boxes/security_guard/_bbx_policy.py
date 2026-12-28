"""Shared BBX payload, branch binding and scope checks for the host hooks."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
import os
from pathlib import Path

from contracts.cli.cli_contract import extract_mcp_host_path_access, extract_mcp_verify_cmds
from contracts.ports.guard_contract import (
    BranchBindingLookup, BranchWorktreeStatus, ExtractedBbxCommand, GuardVerdict, HostToolRequest, SubagentLock,
)
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR
from contracts.primitives.batch_edits import parse_batch_edits
from contracts.primitives.json_strict import loads_strict
from contracts.primitives.path_rules import (
    allows_path, compile_scope, is_metadata_path, matches_path_globs, scope_contains, scope_patterns, strict_shrink,
    write_scopes_overlap,
)
from contracts.primitives.runtime_env import resolve_host_home
from vocab.ids import (
    CHILD_WORKTREES_DIR, DELEGATION_BRANCH_SEP, MAIN_REF, is_ordinary_branch, parse_branch_ref, parse_run_id,
    parse_slice_id, short_branch_name,
)

from .command_policy import inspect_shell
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, WORKER_READONLY_ROOTS, BranchWriteScope, ProtectedPaths, absolute,
    expand_path, normalize_protected_globs, path_forms, strict_child, touches_named_slice, touches_protected_globs,
    touches_review_archive, touches_worktree_root,
)
from .shell_guard import split_commands


_LEASE_COMMANDS = frozenset({"submit", "wait", "abort"})
_BRANCH_RUN_COMMANDS = frozenset({"run", "reverify", "recast", "land-batch", "update-spec"})


def _confirmation_message(prefix: str, reasons: tuple[str, ...]) -> str:
    return f"{prefix} ({', '.join(reasons)})." if reasons else f"{prefix}."


def _host_denial(reason: str, rule: str = "guard:host.protected_path") -> GuardVerdict:
    if reason == SLICE_WORKTREE_WRITE_DENY:
        rule = "guard:host.slice_write"
    return GuardVerdict("deny", reason, rule=rule)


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
    return normalize_protected_globs(patterns)


def _effective_protect(lock: SubagentLock, status: BranchWorktreeStatus) -> tuple[str, ...]:
    locked = normalize_protected_globs(lock.protect)
    snapshot = normalize_protected_globs(status.protect)
    return normalize_protected_globs(tuple(dict.fromkeys((*locked, *snapshot))))


def _write_scope(lock: SubagentLock, status: BranchWorktreeStatus) -> BranchWriteScope:
    return BranchWriteScope(
        lock.role, _effective_protect(lock, status), compile_scope(status.allowed_scope),
        tuple(compile_scope(scope) for scope in status.active_delegation_scopes + status.active_worker_scopes),
    )


def _submit_specs(args: Mapping) -> Iterator[Mapping]:
    slices = args["slices"]
    if not isinstance(slices, list) or not slices:
        raise ValueError("Expected inline slices.")
    for item in slices:
        if not isinstance(item, Mapping) or ("spec" in item and item.keys() - {"slice_id", "read_pins", "spec"}):
            raise ValueError("Invalid or ambiguous slice.")
        spec = item.get("spec", item)
        if not isinstance(spec, Mapping):
            raise ValueError("Invalid slice spec.")
        yield spec


def _inline_edit_denial(
    args: Mapping, inherited: tuple[str, ...] = (), *, deputy: bool = False,
) -> GuardVerdict | None:
    """Check concrete edits against their own slice, including both rename endpoints."""
    outside = "guard:deputy.outside_allow" if deputy else "guard:host.branch_protect"
    protect = "guard:deputy.protect" if deputy else "guard:host.branch_protect"
    try:
        if "slices" in args:
            specs = _submit_specs(args)
        elif isinstance(args.get("patch"), Mapping):
            specs = (args["patch"],)
        else:
            return None
        batch_protect = _protect_patterns(args.get("protect"))
        for spec in specs:
            if "edits" not in spec:
                continue
            # A patch without an explicit scope cannot prove ownership at this boundary.
            scope = spec["scope"]
            allowed = compile_scope(scope["allowed"])
            local = scope["protected"] if "patch" in args else scope.get("protected", ())
            protected = tuple(dict.fromkeys((*inherited, *batch_protect, *scope_patterns(local))))
            for edit in parse_batch_edits(spec["edits"]):
                for path in (edit.path, edit.from_path):
                    if path is None:
                        continue
                    if not allows_path(path, allowed):
                        return _host_denial("Inline edit is outside the slice scope.", outside)
                    if matches_path_globs(path, protected):
                        return _host_denial("Inline edit targets a protected path.", protect)
    except (AttributeError, KeyError, TypeError, ValueError):
        return _host_denial("Invalid inline edits or unverifiable slice scope.", outside)
    return None


def _submit_scopes(args: Mapping) -> Iterator[list[str]]:
    if "slices" not in args:
        yield scope_patterns(args.get("allow", ()))
        return
    for spec in _submit_specs(args):
        yield scope_patterns(spec.get("scope", {}).get("allowed", ()))


def _submit_denial(
    args: Mapping, lock: SubagentLock | None = None, status: BranchWorktreeStatus | None = None,
) -> GuardVerdict | None:
    deputy = lock is not None and lock.role == "deputy"
    outside = "guard:deputy.outside_allow" if deputy else "guard:host.branch_protect"
    protect = "guard:deputy.protect" if deputy else "guard:host.branch_protect"
    required = _effective_protect(lock, status) if deputy else ()
    if deputy and not _covers_protect(required, _protect_patterns(status.protect), args):
        return _host_denial("Submit must retain all protected branch globs.", protect)
    try:
        allowed = compile_scope(status.allowed_scope) if deputy else ()
        # Worker replay belongs to OCC. Only delegations and earlier slices compete here.
        occupied = [compile_scope(group) for group in status.active_delegation_scopes] if status else []
        if not (deputy or occupied or "slices" in args or "allow" in args):
            return None
        for patterns in _submit_scopes(args):
            scope = compile_scope(patterns)
            if not scope or deputy and not scope_contains(allowed, scope):
                return _host_denial("Cannot verify slice writes within the available scope.", outside)
            # A broad lease can contain protected files. Explicit protected targets remain forbidden.
            for pattern, atom in zip(patterns, scope):
                literal = atom.leaf is not None and (not atom.dirs or not any(c in atom.leaf for c in "*?"))
                if is_metadata_path(pattern) or literal and required and matches_path_globs(pattern, required):
                    return _host_denial("Slice targets a protected path.", protect)
            for other in occupied:
                if witness := write_scopes_overlap(scope, other):
                    return _host_denial(f"Slice write scopes conflict at {witness}.", protect)
            occupied.append(scope)
    except (AttributeError, TypeError, ValueError):
        return _host_denial("Invalid or unverifiable slice scope.", outside)
    return None


def _scope_protect(spec: Mapping) -> object:
    scope = spec.get("scope")
    return scope.get("protected") if isinstance(scope, Mapping) else None


def _covers_protect(required: tuple[str, ...], inherited: tuple[str, ...], args: Mapping) -> bool:
    covered = set(inherited) | set(_protect_patterns(args.get("protect")))
    missing = set(required) - covered
    if not missing:
        return True
    return "slices" in args and all(
        missing.issubset(_protect_patterns(_scope_protect(spec))) for spec in _submit_specs(args)
    )


def _session_scratch(req: HostToolRequest, home: Path, *, require_binding: bool = False) -> tuple[str, ...]:
    """Bind both HOME spellings to one session. Never infer two writable sessions."""
    cid = req.conversation_id
    if require_binding and not (cid and req.transcript_path):
        return ()
    brains = {Path(expand_path(WORKER_READONLY_ROOTS[0], base)) for base in (home, home.resolve())}
    if req.transcript_path:
        path = Path(req.transcript_path)
        relative = next((path.relative_to(brain) for brain in brains if path.is_relative_to(brain)), None)
        if relative is None or len(relative.parts) < 2 or ".." in relative.parts:
            return ()
        if cid and cid != relative.parts[0]:
            return ()
        cid = relative.parts[0]
        if relative.parts[1] == "scratch" or any(
            part.is_symlink() for part in (path, *path.parents) if part not in (home, home.resolve())
            and (part.is_relative_to(home) or part.is_relative_to(home.resolve()))
        ):
            return ()
    if not cid or Path(cid).parts != (cid,) or cid.startswith("."):
        return ()
    sessions = (brain / cid for brain in brains)
    return tuple(
        str(session / "scratch") for session in sessions
        if session.is_dir() and not session.is_symlink() and not (session / "scratch").is_symlink()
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
        if scope.denial(raw, child):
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


def _run_binding_denial(
    subcommand: str, args: Mapping, lock: SubagentLock, status: BranchWorktreeStatus,
    binding: BranchBindingLookup | None,
) -> str:
    try:
        run_id = parse_run_id(args.get("run_id"))
        slice_id = parse_slice_id(args["slice_id"]) if args.get("slice_id") else None
        required = _effective_protect(lock, status)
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


def _check_branch_bbx(
    subcommand: str, args: Mapping, cwd: str, protected: ProtectedPaths, lock: SubagentLock,
    binding: BranchBindingLookup | None, req: HostToolRequest, status: BranchWorktreeStatus,
) -> str:
    if args.get("slices") == "-" or args.get("patch") == "-":
        return "BBX payload must be available for branch policy inspection."
    repo = args.get("repo")
    if repo is not None:
        allowed_repos = [lock.repo]
        if subcommand == "exec" and status.registered is True:
            allowed_repos.append(str(status.child_wt))
        if not any(path_forms(absolute(repo, cwd, protected.home)) == path_forms(root) for root in allowed_repos):
            return "BBX repository argument differs from the branch lock."
    if subcommand == "delegate" and lock.role == "deputy" and args["action"] == "shrink":
        if not strict_shrink(compile_scope(args["allow"]), compile_scope(status.allowed_scope)):
            return "Delegation shrink must narrow the active write scope."
    if subcommand in _LEASE_COMMANDS or subcommand == "review":
        branch = args["branch"]
        if "/" not in branch and branch != "HEAD" and branch.casefold() != short_branch_name(MAIN_REF):
            branch = f"feat/{branch}"
        if short_branch_name(parse_branch_ref(branch)) != lock.branch:
            return f"BBX {subcommand} targets a different branch."
        if subcommand in {"submit", "review"} and lock.role == "squad_lead" and not _covers_protect(
            _effective_protect(lock, status), _protect_patterns(status.protect), args,
        ):
            return f"BBX {subcommand} must retain all protected branch globs."
    if subcommand in {"exec", "review"} and "out" in args:
        for operand, write in extract_mcp_host_path_access(subcommand, args):
            if write and (reason := _exec_out_denial(
                operand, lock, status, req, cwd, protected, allow_child=subcommand == "exec",
            )):
                return reason
        return ""
    if subcommand in _BRANCH_RUN_COMMANDS or subcommand == "status" and args.get("run_id"):
        return _run_binding_denial(subcommand, args, lock, status, binding)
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
    branch = short_branch_name(parse_branch_ref(branch))
    if not branch.startswith(lock.branch + DELEGATION_BRANCH_SEP):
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
        home = resolve_host_home()
        location = absolute(cwd or ".", os.getcwd(), home)
        paths = replace(ProtectedPaths.for_host(home, host_role="locked"), checkout=location)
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
    raw_repo = args.get("repo", "." if subcommand == "consult" else None)
    repo = absolute(raw_repo, cwd, protected.home) if raw_repo else None
    if repo and protected.touches(repo, include_ancestors=True, write=subcommand not in {"exec", "status", "consult"}):
        return "BBX repository contains a protected path."
    # Suppress the MCP repo default when projecting just the file operands.
    files = {**args, "repo": None}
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
        if denial := _inline_edit_denial(args):
            return denial.reason
        paths = ProtectedPaths.for_host(resolve_host_home(), host_role="subagent" if subcommand == "consult" else "coordinator")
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


def _reserved_branch(subcommand: str, args: Mapping, *, deputy: bool = False) -> bool:
    """Only delegation operations can address a reserved child branch."""
    branch = args.get("branch", "")
    if subcommand == "branch" and not is_ordinary_branch(args.get("base", "")):
        return True
    if subcommand == "delegate" and args.get("action") == "open":
        return not is_ordinary_branch(branch) or not is_ordinary_branch(args["deputy_id"])
    if is_ordinary_branch(branch):
        return False
    if subcommand in ("delegate", "merge-branch") or deputy and subcommand in _LEASE_COMMANDS:
        parent, _, child = branch.rpartition(DELEGATION_BRANCH_SEP)
        return not parent or not child or not is_ordinary_branch(parent) or not is_ordinary_branch(child)
    return True
