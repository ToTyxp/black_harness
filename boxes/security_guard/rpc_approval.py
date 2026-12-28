"""Evaluate Codex approvals against the same immutable policy as the turn profile."""

from __future__ import annotations

from collections.abc import Mapping
import os
import shlex

from contracts.ports.guard_contract import (
    RPC_APPROVAL_METHODS, RPC_COMMAND_APPROVAL, RPC_FILE_CHANGE_APPROVAL, RPC_PERMISSIONS_APPROVAL,
    RpcApprovalDecision, RpcApprovalRequest, TurnSandboxPolicy, TurnSandboxRequest,
)
from contracts.primitives.runtime_env import resolve_host_home

from .command_policy import inspect_shell
from .policy import ProtectedPaths, absolute, contained
from .sandbox import resolve_turn_sandbox
from .shell_guard import SHELL_EVAL, SHELLS, split_commands


def _mapping(value: object) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError("RPC object is malformed")
    return value


def _list(value: object) -> list | tuple:
    if not isinstance(value, (list, tuple)):
        raise ValueError("RPC path or argument list is malformed")
    return value


def _path(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("RPC path is malformed")
    return value


def _command(value: object) -> str:
    if isinstance(value, str):
        return value
    argv = _list(value)
    if not argv or not all(isinstance(arg, str) for arg in argv) or not argv[0].strip():
        raise ValueError("RPC command is malformed")
    if (len(argv) == 3 and os.path.dirname(argv[0]) in ("", "/bin", "/usr/bin")
            and os.path.basename(argv[0]) in SHELLS and SHELL_EVAL.fullmatch(argv[1])):
        return argv[2]
    return shlex.join(argv)


def _file_changes(params: Mapping) -> list[str]:
    paths = []
    changes = list(_mapping(params.get("fileChanges", {})).items())
    for raw in _list(params.get("changes", [])):
        change = _mapping(raw)
        changes.append((change.get("path"), change))
    for path, raw in changes:
        paths.append(_path(path))
        change = _mapping(raw)
        kind = change.get("kind", {})
        for entry in (change, {} if isinstance(kind, str) else _mapping(kind)):
            for key in ("move_path", "movePath", "newPath", "oldPath"):
                if entry.get(key) is not None:
                    paths.append(_path(entry[key]))
    return paths


def _permission_paths(permissions: Mapping) -> list[tuple[str, bool]]:
    if permissions.keys() - {"fileSystem", "network"}:
        raise ValueError("Unsupported RPC permissions")
    if permissions.get("fileSystem") is None:
        return []
    filesystem = _mapping(permissions["fileSystem"])
    if filesystem.keys() - {"read", "write", "entries"}:
        raise ValueError("Unsupported file system permissions")
    paths = []
    for key in ("read", "write"):
        if filesystem.get(key) is not None:
            paths.extend((_path(path), key == "write") for path in _list(filesystem[key]))
    entries = filesystem.get("entries")
    for raw_entry in _list(entries if entries is not None else []):
        entry = _mapping(raw_entry)
        spec = _mapping(entry.get("path"))
        if spec.get("type") not in (None, "path") or entry.get("access") not in ("read", "write"):
            raise ValueError("RPC permission needs explicit file system access")
        paths.append((_path(spec.get("path")), entry["access"] == "write"))
    return paths


def _turn_policy(req: RpcApprovalRequest) -> TurnSandboxPolicy:
    if req.sandbox_policy is not None:
        policy = req.sandbox_policy
        if policy.allow_git_write and policy.git_dir_access != "write":
            raise ValueError("Git write approval requires writable Git metadata")
        return policy
    return resolve_turn_sandbox(TurnSandboxRequest(
        role=req.role, sandbox=req.sandbox, cwd=req.cwd, repo=req.repo,
        config_dir=req.config_dir or None, turn_tmp=req.turn_tmp or None,
    ))


_OUTSIDE = RpcApprovalDecision(
    False, "RPC request touches a protected or out-of-bounds path.", "guard:rpc.outside_turn_sandbox",
)
_NETWORK = RpcApprovalDecision(False, "Network access is disabled for this turn.", "guard:rpc.network_denied")


def _command_denial(
    params: Mapping, cwd: str, protected: ProtectedPaths, policy: TurnSandboxPolicy,
) -> RpcApprovalDecision | None:
    command = _command(params.get("command"))
    segments = split_commands(command, protected.home)
    if "\x00" in command or not any(part.words for part in segments):
        raise ValueError("Missing command")
    if (params.get("sandboxPermissions") not in (None, "use_default")
            or params.get("proposedExecpolicyAmendment") or params.get("requireEscalated")):
        return RpcApprovalDecision(False, "Cannot expand turn permissions.", "guard:rpc.escalation_denied")
    result = inspect_shell(segments, cwd, protected, rpc_policy=policy)
    if result.denied:
        return RpcApprovalDecision(False, result.denied, result.rule or "guard:rpc.escalation_denied")
    return None


def _evaluate(req: RpcApprovalRequest) -> RpcApprovalDecision:
    if req.role == "worker" or (req.sandbox_policy is not None and req.sandbox_policy.role == "worker"):
        return RpcApprovalDecision(False, "Worker tools are disabled.", "guard:rpc.worker_tools_denied")
    if req.method not in RPC_APPROVAL_METHODS:
        return RpcApprovalDecision(False, "Unsupported RPC approval method.", "guard:rpc.invalid_request")
    params = _mapping(req.params)
    if params.get("networkApprovalContext") is not None or params.get("proposedNetworkPolicyAmendments"):
        return _NETWORK
    requested = []
    for key in ("permissions", "additionalPermissions"):
        if params.get(key) is not None:
            permissions = _mapping(params[key])
            if permissions.get("network") is not None:
                return _NETWORK
            requested.extend(_permission_paths(permissions))
    if req.method == RPC_PERMISSIONS_APPROVAL and params.get("permissions") is None:
        raise ValueError("Missing permissions")

    changes = _file_changes(params)
    if req.method == RPC_FILE_CHANGE_APPROVAL and not changes:
        return RpcApprovalDecision(False, "File changes require concrete targets.", "guard:rpc.pathless_file_change")
    actions = params.get("commandActions")
    for raw_action in _list(actions if actions is not None else []):
        action = _mapping(raw_action)
        if action.get("path") is not None:
            requested.append((_path(action["path"]), False))

    policy = _turn_policy(req)
    home = resolve_host_home()
    protected = ProtectedPaths.for_turn(home, policy)
    cwd = policy.cwd if params.get("cwd") is None else absolute(_path(params["cwd"]), policy.cwd, home)
    if protected.touches(cwd) or not contained(cwd, policy.cwd):
        return _OUTSIDE
    if params.get("grantRoot") is not None:
        requested.append((_path(params["grantRoot"]), True))
    for path in changes:
        raw = absolute(path, cwd, home)
        if protected.touches(raw, include_ancestors=True, write=True):
            return _OUTSIDE
        if os.path.basename(raw) in ("", ".", "..") or os.path.isdir(raw):
            raise ValueError("File change requires a file target")
    for path, write in requested:
        raw = absolute(path, cwd, home)
        if protected.touches(raw, include_ancestors=True, write=write):
            return _OUTSIDE
    if req.method == RPC_COMMAND_APPROVAL and (denial := _command_denial(params, cwd, protected, policy)):
        return denial
    return RpcApprovalDecision(True, rule=policy.policy_id)


def evaluate_rpc_approval(req: RpcApprovalRequest) -> RpcApprovalDecision:
    try:
        return _evaluate(req)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return RpcApprovalDecision(False, "RPC approval arguments cannot be verified.", "guard:rpc.invalid_request")
