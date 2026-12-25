"""Frozen app-server thread parameters and sandbox checks."""

from contracts.ports.guard_contract import TurnSandboxPolicy


DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS = "Follow the task instructions and report the outcome accurately."


def _thread_params(request: dict, policy: TurnSandboxPolicy, service_tier: str | None) -> dict:
    config = {
        "features": {"multi_agent": policy.sandbox != "worktree" and bool(request.get("multi_agent"))},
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
            or not policy.turn_tmp or policy.turn_tmp not in roots
            or any(not isinstance(root, str) or policy.filesystem.get(root) != "write" for root in roots)):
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
    if "cwd" in settings and settings["cwd"] != policy.cwd:
        raise SandboxMismatch("Codex thread does not match the requested working directory")
    if opening or "sandbox" in settings:
        _check_sandbox(settings.get("sandbox"), policy)
    if "sandboxPolicy" in settings:
        _check_sandbox(settings["sandboxPolicy"], policy)
