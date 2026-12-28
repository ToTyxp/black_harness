"""Defaults for runtime entry points and release configuration."""

from contracts.cli.cli_contract import (
    MCP_CHILD_TERM_GRACE_SEC as MCP_CHILD_TERM_GRACE_SEC,
    MCP_IO_POLL_SEC as MCP_IO_POLL_SEC,
    MCP_OUTPUT_LIMIT_BYTES as MCP_OUTPUT_LIMIT_BYTES,
    MCP_PREVIEW_BYTES as MCP_PREVIEW_BYTES,
    MCP_SHUTDOWN_GRACE_SEC as MCP_SHUTDOWN_GRACE_SEC,
    RUNS_HOME_SUBDIR as RUNS_HOME_SUBDIR,
)
from contracts.primitives.runtime_env import runtime_dirs

DEFAULT_CONFIG_DIR, DEFAULT_LOG_DIR = runtime_dirs({})
STABLE_RELEASES: tuple[str, ...] = ("3a2f9d53a8a7c4eef1735763785249425c3a2826",)

HOOK_TIMEOUT_SEC = 10
CONFIRM_TIMEOUT_SEC = 90
CODEX_GUARD_TIMEOUT_SEC = CONFIRM_TIMEOUT_SEC + 20
