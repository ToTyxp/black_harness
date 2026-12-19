"""Canonical release rule file list and guard defaults owned by boxes/security_guard."""

from contracts.policies.guard_policy import get_guard_policy

RELEASE_RULE_FILES = get_guard_policy().host_confirmation.release_rule_files

TRANSCRIPT_MAX_LINES = 15
TRANSCRIPT_MAX_RECORD_BYTES = 1024 * 1024
APPROVAL_POLICY_MAX_BYTES = 1024 * 1024

SLICE_WORKTREE_SCAN_MAX_DEPTH = 2
GIT_MUTATION_PROBE_TIMEOUT_SECONDS = 5
NESTED_SHELL_MAX_DEPTH = 3
SHELL_MAX_BINDING_STATES = 32
SHELL_MAX_WORKING_DIRECTORIES = 32
