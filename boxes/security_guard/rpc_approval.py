"""Evaluate Codex approval requests and encode the matching protocol result."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shlex

from contracts.guard_contract import RpcApprovalDecision, RpcApprovalRequest

from .command_policy import inspect_shell
from .defaults import APPROVAL_POLICY_MAX_BYTES
from .policy import ProtectedPaths, absolute, contained, path_forms, worker_readonly_paths, worker_seatbelt_denied_paths
from .shell_guard import SHELL_EVAL, SHELLS, split_commands


LEGACY = frozenset({"execCommandApproval", "applyPatchApproval"})
_COMMANDS = frozenset({"execCommandApproval", "item/commandExecution/requestApproval"})
_PATCHES = frozenset({"applyPatchApproval", "item/fileChange/requestApproval"})
_PERMISSIONS = "item/permissions/requestApproval"


def _wire(req: RpcApprovalRequest, accept: bool) -> dict:
    if req.method == _PERMISSIONS:
        permissions = req.params.get("permissions") if accept else None
        return {"permissions": permissions or {}}
    if req.method in LEGACY:
        return {"decision": "approved" if accept else {"denied": {"rejection": "BBX approval policy"}}}
    return {"decision": "accept" if accept else "decline"}


def _mapping(value: object) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError("RPC object is malformed")
    return value


def _list(value: object) -> list | tuple:
    if not isinstance(value, (list, tuple)):
        raise ValueError("RPC path or argument list is malformed")
    return value


def _command(value: object) -> str:
    if isinstance(value, str):
        return value
    argv = _list(value)
    if not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("RPC command is malformed")
    if len(argv) == 3 and os.path.basename(argv[0]) in SHELLS and SHELL_EVAL.fullmatch(argv[1]):
        return argv[2]
    return shlex.join(argv)


def _file_changes(params: Mapping) -> list[str]:
    paths = []
    for path, change in _mapping(params.get("fileChanges", {})).items():
        paths.append(path)
        change = _mapping(change)
        for key in ("move_path", "movePath", "newPath", "oldPath"):
            if change.get(key) is not None:
                paths.append(change[key])
    if params.get("grantRoot") is not None:
        paths.append(params["grantRoot"])
    return paths


def _permission_paths(permissions: Mapping, *, readonly: bool) -> list[tuple[str, bool]]:
    if permissions.keys() - {"fileSystem", "network"}:
        raise ValueError("Unsupported RPC permissions")
    if readonly and permissions.get("network"):
        raise ValueError("Read-only approvals cannot grant network permissions")
    filesystem = _mapping(permissions.get("fileSystem") or {})
    if filesystem.keys() - {"read", "write", "entries"}:
        raise ValueError("Unsupported file system permissions")
    reads = _list(filesystem.get("read") or [])
    writes = _list(filesystem.get("write") or [])
    paths = [(path, False) for path in reads] + [(path, True) for path in writes]
    if readonly and writes:
        raise ValueError("Read-only approvals cannot grant write permissions")
    for raw_entry in _list(filesystem.get("entries") or []):
        entry = _mapping(raw_entry)
        spec = _mapping(entry.get("path"))
        if spec.get("type") not in (None, "path"):
            raise ValueError("RPC permission needs an explicit file system path")
        write = entry.get("access") != "read"
        if readonly and write:
            raise ValueError("Read-only approvals require read access")
        paths.append((spec.get("path"), write))
    return paths


def _custom_roots(config: Path | None, checkout: str, home: Path) -> set[str]:
    if config is None:
        return set()
    try:
        fd = os.open(config / "approval_policy.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return set()
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(APPROVAL_POLICY_MAX_BYTES + 1)
    if len(raw) > APPROVAL_POLICY_MAX_BYTES:
        raise ValueError("RPC approval policy is too large")
    settings = _mapping(json.loads(raw))
    return {form for path in _list(settings.get("deny_roots", [])) for form in path_forms(absolute(path, checkout, home))}


def _approval_reason(req: RpcApprovalRequest) -> str:
    if req.method not in (_COMMANDS | _PATCHES | {_PERMISSIONS}):
        return "Unsupported RPC approval method."
    if req.readonly and req.method in _PATCHES:
        return "Read-only sessions cannot approve file changes."
    if not req.cwd and not req.repo:
        return "RPC approval needs a checkout path."
    home = Path.home()
    checkout = absolute(req.cwd or req.repo, os.getcwd(), home)
    config = Path(absolute(req.config_dir, checkout, home)) if req.config_dir else None
    roots = worker_seatbelt_denied_paths(config, home=home) | _custom_roots(config, checkout, home)
    if req.repo:
        repo = absolute(req.repo, checkout, home)
        if not contained(checkout, repo):
            roots |= path_forms(repo)
    protected = ProtectedPaths(home, roots, checkout, readonly_roots=worker_readonly_paths(home))
    params = _mapping(req.params)
    cwd = absolute(params.get("cwd") or ".", checkout, home)
    if protected.touches(cwd, git_admin=True) or not contained(cwd, checkout):
        return "RPC working directory is outside the approved checkout."
    requested = [(path, True) for path in _file_changes(params)]
    if req.readonly and requested:
        return "Read-only sessions cannot grant file changes."
    key = "permissions" if req.method == _PERMISSIONS else "additionalPermissions"
    requested.extend(_permission_paths(_mapping(params.get(key) or {}), readonly=req.readonly))
    for raw_action in _list(params.get("commandActions") or []):
        action = _mapping(raw_action)
        if action.get("path") is not None:
            requested.append((action["path"], False))
    for path, write in requested:
        if not isinstance(path, str) or not path:
            return "RPC request has an invalid path."
        raw = absolute(path, cwd, home)
        if protected.touches(raw, include_ancestors=True, write=write, git_admin=True) or (
            req.readonly and not contained(raw, checkout) and not protected.is_readonly_allowed(raw)
        ):
            return "RPC request touches a protected or out-of-bounds path."
    if req.method in _COMMANDS:
        command = _command(params.get("command"))
        if not command.strip() or "\x00" in command:
            return "RPC command is missing or malformed."
        result = inspect_shell(
            split_commands(command, home), cwd, protected,
            boundary=checkout if req.readonly else "", worker=True, readonly=req.readonly,
        )
        return result.denied
    return ""


def evaluate_rpc_approval(req: RpcApprovalRequest) -> RpcApprovalDecision:
    try:
        reason = _approval_reason(req)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        reason = "RPC approval arguments cannot be verified."
    return RpcApprovalDecision(not reason, _wire(req, not reason), reason)
