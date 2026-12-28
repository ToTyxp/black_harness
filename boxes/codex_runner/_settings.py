"""Frozen app-server thread parameters and sandbox checks."""

from pathlib import Path

from contracts.ports.guard_contract import TurnSandboxPolicy
from contracts.primitives.runtime_env import resolve_canonical_path


DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS = "Follow the task instructions and report the outcome accurately."


def _thread_params(request: dict, policy: TurnSandboxPolicy, service_tier: str | None) -> dict:
    if policy.role == "worker":
        features = {
            "shell_tool": False, "unified_exec": False, "unified_exec_tty": False,
            "shell_snapshot": False, "multi_agent": False, "multi_agent_v2": False,
        }
    else:
        multi_agent = bool(request.get("multi_agent"))
        features = {"multi_agent": multi_agent, "multi_agent_v2": multi_agent}
    config = {
        "features": features,
        "default_permissions": policy.profile_name,
        "permissions": {policy.profile_name: {
            "filesystem": dict(policy.filesystem), "network": {"enabled": policy.network_access},
        }},
        "shell_environment_policy": {"inherit": "core", "set": dict(policy.env_set)},
    }
    if request.get("effort"):
        config["model_reasoning_effort"] = request["effort"]
    params = {
        "cwd": policy.cwd,
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "developerInstructions": request["instructions"] or DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS,
    }
    if policy.sandbox == "readonly":
        config["project_doc_max_bytes"] = 0
    if request.get("model"):
        params["model"] = request["model"]
    if service_tier:
        params["serviceTier"] = service_tier
    params["config"] = config
    return params


class SandboxMismatch(ValueError):
    """A security mismatch cannot authorize recovery of a draft."""


def _check_sandbox(sandbox: object, policy: TurnSandboxPolicy) -> None:
    if not isinstance(sandbox, dict) or sandbox.get("networkAccess") is not False:
        raise SandboxMismatch("Codex did not confirm disabled network access")
    roots = sandbox.get("writableRoots", [])
    if policy.sandbox == "readonly":
        if sandbox.get("type") != "readOnly" or roots != []:
            raise SandboxMismatch("Codex did not confirm a read-only sandbox")
        return
    # Codex implies cwd and can list explicitly writable children (e.g. .git) separately.
    if (sandbox.get("type") != "workspaceWrite" or sandbox.get("excludeSlashTmp") is not True
            or sandbox.get("excludeTmpdirEnvVar") is not True or not isinstance(roots, list)
            or not policy.turn_tmp or any(not isinstance(root, str) or not Path(root).is_absolute() for root in roots)):
        raise SandboxMismatch("Invalid Codex workspace sandbox")
    actual = {resolve_canonical_path(root) for root in roots}
    allowed = {resolve_canonical_path(root) for root, mode in policy.filesystem.items() if mode == "write"}
    if resolve_canonical_path(policy.turn_tmp) not in actual or not actual <= allowed:
        raise SandboxMismatch("Codex workspace sandbox does not match the frozen writable roots")


def _check_security(settings: dict, policy: TurnSandboxPolicy, *, opening: bool = False) -> None:
    for key, expected in (("approvalPolicy", "on-request"), ("approvalsReviewer", "user")):
        if (opening or key in settings) and settings.get(key) != expected:
            raise SandboxMismatch(f"Codex did not confirm {key}={expected}")
    if opening or "activePermissionProfile" in settings:
        profile = settings.get("activePermissionProfile")
        if isinstance(profile, dict) and profile.get("extends") is None:
            profile = profile.get("id")
        if profile != policy.profile_name:
            raise SandboxMismatch("Codex activePermissionProfile does not match the frozen turn profile")
    if "cwd" in settings and (
        not isinstance(settings["cwd"], str) or not Path(settings["cwd"]).is_absolute()
        or resolve_canonical_path(settings["cwd"]) != resolve_canonical_path(policy.cwd)
    ):
        raise SandboxMismatch("Codex thread does not match the requested working directory")
    if opening or "sandbox" in settings:
        _check_sandbox(settings.get("sandbox"), policy)
    if "sandboxPolicy" in settings:
        _check_sandbox(settings["sandboxPolicy"], policy)
