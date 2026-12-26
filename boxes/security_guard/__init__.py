"""Public facade for the host and worker security boundary."""

from contracts.ports.guard_contract import SecurityGuardPort

from ._auth import authenticate
from ._bbx_policy import validate_bbx_paths, validate_verify_command
from .bbx_command import classify_bbx_command
from .codex_guard import inspect_codex_tool
from .defaults import RELEASE_RULE_FILES
from .git_fence import check_git_fence
from .host_guard import evaluate_host_tool
from .policy import CREDENTIAL_ROOTS, CODEX_SENSITIVE_PATHS, worker_seatbelt_denied_paths
from .rpc_approval import evaluate_rpc_approval
from .sandbox import resolve_turn_sandbox


class SecurityGuard(SecurityGuardPort):
    """Provide the same security policy to hooks, approvals, and Git callers."""

    authenticate = staticmethod(authenticate)
    evaluate_host_tool = staticmethod(evaluate_host_tool)
    inspect_codex_tool = staticmethod(inspect_codex_tool)
    validate_verify_command = staticmethod(validate_verify_command)
    validate_bbx_paths = staticmethod(validate_bbx_paths)
    classify_bbx_command = staticmethod(classify_bbx_command)
    evaluate_rpc_approval = staticmethod(evaluate_rpc_approval)
    resolve_turn_sandbox = staticmethod(resolve_turn_sandbox)
    check_git_fence = staticmethod(check_git_fence)
    worker_seatbelt_denied_paths = staticmethod(worker_seatbelt_denied_paths)


__all__ = ["SecurityGuard", "CREDENTIAL_ROOTS", "CODEX_SENSITIVE_PATHS", "RELEASE_RULE_FILES"]
