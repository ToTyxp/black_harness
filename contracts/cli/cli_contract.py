"""Public grammar and validation contract for the BBX CLI and MCP tools."""

from ._cli_grammar import (
    BBX_SUBCOMMANDS as BBX_SUBCOMMANDS,
    OptionSpec as OptionSpec,
    SubcommandSpec as SubcommandSpec,
    build_bbx_parser as build_bbx_parser,
    is_bbx_help_argv as is_bbx_help_argv,
)
from ._cli_mcp import (
    MCP_CALL_TIMEOUT_SEC as MCP_CALL_TIMEOUT_SEC,
    MCP_CHILD_TERM_GRACE_SEC as MCP_CHILD_TERM_GRACE_SEC,
    MCP_CORE_SUBCOMMANDS as MCP_CORE_SUBCOMMANDS,
    MCP_EXPOSED_SUBCOMMANDS as MCP_EXPOSED_SUBCOMMANDS,
    MCP_HOST_TIMEOUT_SEC as MCP_HOST_TIMEOUT_SEC,
    MCP_IO_POLL_SEC as MCP_IO_POLL_SEC,
    MCP_PLUGIN_SERVER_NAMES as MCP_PLUGIN_SERVER_NAMES,
    MCP_RECOVERY_SUBCOMMANDS as MCP_RECOVERY_SUBCOMMANDS,
    MCP_SERVER_KEY as MCP_SERVER_KEY,
    MCP_SHUTDOWN_GRACE_SEC as MCP_SHUTDOWN_GRACE_SEC,
    MCP_TOOL_PREFIX as MCP_TOOL_PREFIX,
    bind_mcp_workspace as bind_mcp_workspace,
    derive_mcp_timeouts as derive_mcp_timeouts,
    build_mcp_tool_schemas as build_mcp_tool_schemas,
    extract_mcp_host_path_access as extract_mcp_host_path_access,
    extract_mcp_verify_cmds as extract_mcp_verify_cmds,
    mcp_args_to_cli_argv as mcp_args_to_cli_argv,
    mcp_tool_name as mcp_tool_name,
    normalize_host_mcp_tool as normalize_host_mcp_tool,
    subcommand_from_mcp_tool as subcommand_from_mcp_tool,
)
from ._cli_options import (
    decode_bbx_namespace as decode_bbx_namespace,
    parse_bbx_subcommand_args as parse_bbx_subcommand_args,
    parse_string_list_option as parse_string_list_option,
    validate_bbx_decoded_options as validate_bbx_decoded_options,
    validate_bbx_subcommand_options as validate_bbx_subcommand_options,
)
from .receipt_contract import (
    CONSULT_INLINE_TEXT_BYTES as CONSULT_INLINE_TEXT_BYTES,
    MCP_OUTPUT_LIMIT_BYTES as MCP_OUTPUT_LIMIT_BYTES,
    MCP_PREVIEW_BYTES as MCP_PREVIEW_BYTES,
    OUTPUT_FAMILIES as OUTPUT_FAMILIES,
    RECEIPT_SPECS as RECEIPT_SPECS,
    compact_submit_result as compact_submit_result,
    encode_cli_receipt as encode_cli_receipt,
    restore_submit_result as restore_submit_result,
)
from contracts.policies.model_policy import VALID_REASONING_EFFORTS as VALID_REASONING_EFFORTS
from contracts.primitives.runtime_env import RUNS_HOME_SUBDIR as RUNS_HOME_SUBDIR

# The MCP bridge reads this literal from the target runtime snapshot.
CLI_CONTRACT_VERSION = "16.0"
