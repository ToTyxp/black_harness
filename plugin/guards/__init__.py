"""Shared BBX runtime guards."""

from .git_fence import (
    HARD_PROTECTED_EXACT, HARD_PROTECTED_PREFIXES, HEX40_RE, LARGE_ASSET_SUFFIXES,
    MAX_STAGED_BLOB_BYTES, RESIDUAL_DEBT_RE, RESIDUAL_TODO_RE, SMELL_RE, SchemaError,
    audit_commit_chain, check_path_scope, fetch_step_tip, match_scope_pattern,
    normalize_rel_repo_path, validate_scope, verify_single_parent_chain, verify_step_ancestry,
)
from .policy import (
    authenticate_session, bbx_internal_roots, host_protected_roots, is_doctor_authorized,
    is_in_mother_repo, is_workspace_paused_fast, worker_seatbelt_denied_paths,
)
from .pool_approval import APPROVAL_METHODS, LEGACY, PERMISSIONS, ApprovalPolicy, approval_response, operation
from .shell_guard import (
    expand_path, extract_script_command, git_subcommand, host_command_denial, host_removal, path_forms,
    sensitive_path, split_flat_commands, unsafe_rm,
)

__all__ = [
    "HARD_PROTECTED_EXACT", "HARD_PROTECTED_PREFIXES", "HEX40_RE", "LARGE_ASSET_SUFFIXES",
    "MAX_STAGED_BLOB_BYTES", "RESIDUAL_DEBT_RE", "RESIDUAL_TODO_RE", "SMELL_RE", "SchemaError",
    "audit_commit_chain", "check_path_scope", "fetch_step_tip", "match_scope_pattern",
    "normalize_rel_repo_path", "validate_scope", "verify_single_parent_chain", "verify_step_ancestry",
    "authenticate_session", "bbx_internal_roots", "host_protected_roots", "is_doctor_authorized",
    "is_in_mother_repo", "is_workspace_paused_fast", "worker_seatbelt_denied_paths",
    "APPROVAL_METHODS", "LEGACY", "PERMISSIONS", "ApprovalPolicy", "approval_response", "operation",
    "expand_path", "extract_script_command", "git_subcommand", "host_command_denial", "host_removal",
    "path_forms", "sensitive_path", "split_flat_commands", "unsafe_rm",
]
