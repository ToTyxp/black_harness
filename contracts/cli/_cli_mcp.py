"""BBX MCP defaults, tool schemas, host call normalization, and CLI wire encoding."""

from __future__ import annotations

from math import ceil, isfinite
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from ._cli_grammar import BBX_SUBCOMMANDS, OptionSpec, SubcommandSpec, _DELEGATE_OPTIONS, _positional_specs
from ._cli_options import (
    _JSON_OPTIONS, _SCOPE_KEYS, _STRING_LIST_OPTIONS, _json_option_error,
    _option_rules_error, _string_list_error, parse_string_list_option,
)
from contracts.primitives.batch_edits import batch_edit_item_schema
from contracts.primitives.json_strict import dumps_strict, load_json_strict
from contracts.policies.model_policy import (
    MAX_WORKER_TURN_SEC, WorkerContextPolicy, get_worker_context_policy,
    DETACH_TIMEOUT_SEC, MAX_TURN_TIMEOUT_SEC, MODEL_CATALOG_TIMEOUT_SEC, WORKER_REASONING_EFFORTS,
)
from contracts.policies.review_policy import (
    GateExecutionPolicy, get_gate_execution_policy, validate_gate_execution_policy,
)
from contracts.ports.runner_contract import POOL_STARTUP_TIMEOUT_SEC
from contracts.ports.worktree_contract import DEFAULT_WAIT_TIMEOUT_SEC, VERIFY_TIMEOUT_SEC
from vocab import DELEGATION_BRANCH_SEP, BbxError

MCP_SERVER_KEY = "bbx"
MCP_PLUGIN_SERVER_NAMES = frozenset({"bbx", "bbx-runtime_bbx"})
MCP_TOOL_PREFIX = "bbx_"
MCP_CORE_SUBCOMMANDS = (
    "branch", "delegate", "submit", "wait", "abort", "review", "exec", "consult", "merge-main", "merge-branch", "status",
)
MCP_RECOVERY_SUBCOMMANDS = ("run", "land-batch", "update-spec", "reverify")
MCP_EXPOSED_SUBCOMMANDS = MCP_CORE_SUBCOMMANDS + MCP_RECOVERY_SUBCOMMANDS
MCP_BRIDGE_HEADROOM_SEC = 30
MCP_HOST_HEADROOM_SEC = 30


def derive_mcp_timeouts(
    turn_sec: float = MAX_TURN_TIMEOUT_SEC,
    verify_sec: int = VERIFY_TIMEOUT_SEC,
    *,
    worker_turn_sec: float = MAX_WORKER_TURN_SEC,
    worker_context: WorkerContextPolicy | None = get_worker_context_policy(),
    gate_policy: GateExecutionPolicy | None = get_gate_execution_policy(),
    startup_sec: float = POOL_STARTUP_TIMEOUT_SEC,
    catalog_sec: float = MODEL_CATALOG_TIMEOUT_SEC,
    detach_sec: float = DETACH_TIMEOUT_SEC,
) -> tuple[int, int]:
    """Cover a turn with a queued gate or a worker conversation with one slice verification."""
    max_context_rounds = worker_context.max_context_rounds if worker_context is not None else 0
    overhead = (startup_sec, catalog_sec, detach_sec)
    durations = (*overhead, turn_sec, worker_turn_sec)
    if (type(verify_sec) is not int or verify_sec <= 0
            or type(max_context_rounds) is not int or max_context_rounds < 0
            or any(type(sec) not in (float, int) or not isfinite(sec) or sec <= 0 for sec in durations)):
        raise ValueError("Expected positive finite timeouts and whole verification seconds")
    if gate_policy is None:
        gate_budget = verify_sec
    else:
        validate_gate_execution_policy(gate_policy)
        gate_budget = gate_policy.queue_timeout_sec + gate_policy.wall_timeout_sec
    serial = turn_sec + sum(overhead) + max(verify_sec, gate_budget)
    if max_context_rounds:
        serial = max(serial, (1 + max_context_rounds) * (worker_turn_sec + sum(overhead)) + verify_sec)
    call = ceil(serial) + MCP_BRIDGE_HEADROOM_SEC
    return call, call + MCP_HOST_HEADROOM_SEC


MCP_CALL_TIMEOUT_SEC, MCP_HOST_TIMEOUT_SEC = derive_mcp_timeouts()
MCP_CHILD_TERM_GRACE_SEC = DETACH_TIMEOUT_SEC + 4.0
# Workers need time after SIGKILL to reap children and flush cancellation responses.
MCP_SHUTDOWN_GRACE_SEC = ceil(MCP_CHILD_TERM_GRACE_SEC) + 5
MCP_IO_POLL_SEC = 0.1
MCP_OUTPUT_LIMIT_BYTES = 1_048_576
MCP_PREVIEW_BYTES = 16_384
CONSULT_INLINE_TEXT_BYTES = MCP_PREVIEW_BYTES

_MCP_VERIFY_CMD_DESCRIPTION = (
    "Runs in a clean temporary checkout with a minimal private .git containing only the candidate commit, "
    "its trees and blobs. The detached HEAD and index are pinned to the candidate. "
    "No parent history, host refs, .git/info/exclude or untracked .env files are copied. "
    "Use focused offline unit tests, contract tests, or syntax checks. "
    "Changes to tracked files, HEAD or the index fail verification."
)
_MCP_INTEGER_OPTIONS = frozenset({"--expect-round", "--max-attempts", "--max-parallel"})
_MCP_NUMBER_OPTIONS = frozenset({"--deadline-ts", "--timeout-sec"})
_MCP_TOOL_DESCRIPTIONS = {
    "delegate": "Open, shrink, escalate, take over or abort a single-level deputy delegation.",
    "branch": "Initialize or update a delivery branch worktree and its deterministic branch contract snapshot (coordinator only).",
    "submit": "Register an idempotent async slice job (write scope X and optional R-pin read set), launch its detached job host, and immediately return tickets.",
    "wait": "Wait with bounded timeout for any active lease on a branch, verify candidate and R-pin, run verify_cmd lock-free, and CAS-absorb into child_wt.",
    "abort": "Explicitly cancel an in-flight lease after pool-side stop confirmation, or verify external binding to release an UNKNOWN sealed lease.",
    "review": "Run an isolated CoW convergence review on a clean delivery branch using the branch contract snapshot.",
    "exec": "Run a model turn with a prompt in a read-only or copy-on-write sandbox.",
    "consult": "Ask a read-only repository question as an unlocked host subagent. The out path holds the full answer.",
    "merge-main": "Merge a verified Plan trunk into main after AGY force_ask or Codex desktop confirmation.",
    "merge-branch": "Merge a verified child branch into the feat/* parent frozen in its snapshot without force_ask. "
                    "The coordinator may merge child branches. A squad lead may merge only ACTIVE delegated "
                    "children directly under their own branch.",
    "status": "Inspect a repository, run, slice, or worker pool.",
    "run": "Run or continue a slice.",
    "land-batch": "Land verified slices on the batch delivery branch.",
    "update-spec": "Apply a patch to a slice specification.",
    "reverify": "Verify a slice again.",
}
_DELIVERY_BRANCH_DESCRIPTION = "Delivery branch name (feat/<slug>)."
_CONTEXT_REFS_DESCRIPTION = (
    "Repository-relative paths, globs or path:start-end (inclusive, one-based lines in the base tree). "
    "Never pass host brain/ or absolute paths."
)
_INHERITED_SESSION_DESCRIPTION = "Omit by default (inherited from the branch snapshot or inferred from plan)."
_MCP_OPTION_DESCRIPTIONS = {
    "status": {
        "--branch": "Filter active branches by delivery branch name. Requires repo and excludes run_id, probe and stats.",
        "--history": 'Set "history" to true to include run and merge history, earlier slice rounds or extended stats. '
                     'Defaults to false. Requires repo or stats.',
    },
    "delegate": {
        "--branch": (f"Ordinary parent feat/<slug> without {DELEGATION_BRANCH_SEP} for open, "
                     f"delegated child feat/<slug>{DELEGATION_BRANCH_SEP}<id> for all other actions."),
        "--deputy-id": "Short deputy slug required for open.",
        "--allow": "Nonempty write scope for open or a strict subset of the current scope for shrink.",
        "--read-pins": "Paths to pin at the parent HEAD on open.",
        "--protect": "Additional protected globs unioned with the parent protections on open.",
        "--goal": "Focused child objective required for open.",
        "--gate": "Deterministic child verification command required for open.",
        "--draft-sha": "Exact frozen draft SHA required for takeover.",
        "--reason": "Optional explanation for escalation or abort.",
    },
    "branch": {
        "--branch": "Plan trunk (feat/<plan>) or child branch (feat/<plan>--<sub*>).",
        "--coordinator": "Set codex for Codex orchestration. Omit to retain the instance or inherit the parent.",
        "--base": "Use main or a feat/* parent branch. Omit to use main for a new branch or retain the frozen base on update.",
        "--plan": "Absolute host file path to the primary-source plan markdown outside worktrees "
                  "(auto-infers agy_session when under ~/.gemini/antigravity/brain/<cid>/).",
        "--goal": "Omit by default when plan is set. Short branch objective and acceptance criteria for unplanned routine tasks.",
        "--gate": "Deterministic branch verification gate command executed inside CoW review sandboxes (e.g. 'make check').",
        "--protect": "Protected repository-relative globs locked for the branch lifecycle.",
        "--agy-session": "Omit by default when plan points inside ~/.gemini/antigravity/brain/<cid>/ (inferred automatically). "
                         "Pass coordinator AGY conversation ID only when plan is omitted.",
        "--frozen-model": "Optional model ceiling frozen for worker execution on this branch.",
        "--max-effort": "Optional worker reasoning effort ceiling frozen for this branch.",
        "--max-attempts": "Optional per-slice attempt ceiling frozen for this branch.",
        "--max-parallel": "Optional parallel worker slot ceiling frozen for this branch.",
        "--deadline-ts": "Optional Unix epoch deadline timestamp frozen for this branch.",
        "--reset": "Omit by default (false). Set true only to force-rotate a fresh branch instance_id and clear prior review history.",
    },
    "submit": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--request-id": "Unique idempotency key per dispatch request; same-parameter retries return the persisted ticket.",
        "--intent": "Omit by default when the branch snapshot already has plan or goal (or on single-slice repairs). "
                    "Pass <=300 chars only to note a multi-wave step boundary, or as the task objective on standalone unplanned calls. "
                    "Never restate plan prose, file lists, or lint rules.",
        "--read-pins": "Optional repository-relative file paths whose Git blob OIDs are verified unchanged before wait absorption.",
        "--protect": "Omit when initialized via bbx_branch (unioned automatically with the locked branch snapshot protect globs).",
        "--context-refs": _CONTEXT_REFS_DESCRIPTION,
        "--plan": "Omit when initialized via bbx_branch (inherited automatically from the branch snapshot).",
        "--prior-review": "Omit by default (the latest blocking ISSUES_FOUND review report from the branch snapshot is "
                          "attached automatically on repair runs).",
        "--agy-session": _INHERITED_SESSION_DESCRIPTION,
        "--max-attempts": "Optional positive integer attempt limit per slice (bounded by branch budget ceiling).",
        "--run-id": "Omit to generate a run ID. Reuse an existing ID with the same slice manifest to retry submission.",
    },
    "wait": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--lease-ids": "Optional subset of lease IDs to wait on; omit to wait on any open lease for the branch.",
        "--timeout-sec": f"Bounded wait timeout in seconds (default {DEFAULT_WAIT_TIMEOUT_SEC:g}s to stay below MCP call timeout).",
    },
    "abort": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--lease-id": "Target lease ID to interrupt or unseal after pool-side stop / external binding verification.",
        "--reason": "Concise operator reason recorded in lease audit history.",
    },
    "review": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--focus": "Omit by default. Pass <=300 chars only for handoff thin-wiring notes or unspoken watchpoints "
                   "(required only on standalone calls without a branch snapshot or plan). Never restate plan prose, file lists, or lint rules.",
        "--multi-agent": "Omit for automatic selection by review scope and size. Set true to enable or false to disable.",
        "--gate": "Omit when initialized via bbx_branch (inherited from the branch snapshot). Deterministic branch verification gate command.",
        "--plan": "Omit when initialized via bbx_branch (inherited from the branch snapshot).",
        "--prior-review": "Omit by default (latest review report from the branch snapshot is attached automatically on re-review).",
        "--protect": "Omit when initialized via bbx_branch (inherited from the branch snapshot).",
        "--out": "Omit by default (runtime writes an immutable archive report in scratch/ or temp outside worktrees and records "
                 "it in the branch snapshot; pass an explicit path outside child_wt only to export an extra copy).",
        "--agy-session": _INHERITED_SESSION_DESCRIPTION,
    },
    "consult": {
        "--prompt": "Absolute host path to the question file. Supply this or prompt_text.",
        "--prompt-text": "Inline question to investigate in the repository. Supply this or prompt.",
        "--effort": "Reasoning effort for the read-only investigation.",
        "--multi-agent": "Enable parallel exploration for broad questions. Defaults to false.",
    },
    "exec": {
        "--prompt": "Absolute host file path outside branch and slice worktrees.",
        "--prompt-text": "Exploration question or ad-hoc CoW diagnostic prompt. Use bbx_review for branch convergence reviews.",
        "--instructions": "Trusted absolute host file path outside branch and slice worktrees.",
        "--schema": "Trusted absolute host JSON Schema path outside branch and slice worktrees.",
        "--out": "Absolute host output path; parent directories are created automatically.",
        "--agy-session": "Coordinator AGY conversation ID granting zero-copy read-only access to ~/.gemini/antigravity/brain/<cid>/.",
        "--multi-agent": "Omit by default (false). Set true only for broad multi-module exploration.",
    },
}


def mcp_tool_name(subcommand: str) -> str:
    """Return the MCP spelling of a CLI subcommand."""
    return MCP_TOOL_PREFIX + subcommand.replace("-", "_")


def subcommand_from_mcp_tool(tool_name: str) -> Optional[str]:
    """Resolve an unqualified BBX MCP tool name to an exposed subcommand."""
    if not tool_name.startswith(MCP_TOOL_PREFIX):
        return None
    subcommand = tool_name[len(MCP_TOOL_PREFIX):].replace("_", "-")
    return subcommand if subcommand in MCP_EXPOSED_SUBCOMMANDS else None


_HOST_MCP_META_KEYS = frozenset({"toolSummary"})


def _is_bbx_mcp_server(server: Any) -> bool:
    return isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_bbx"))


def _strip_host_mcp_meta(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate and strip host-injected MCP metadata keys like toolSummary."""
    present = _HOST_MCP_META_KEYS.intersection(arguments.keys())
    if not present:
        return arguments
    for key in present:
        if not isinstance(arguments[key], str):
            raise ValueError(f"{key} requires a string")
    return {key: value for key, value in arguments.items() if key not in _HOST_MCP_META_KEYS}


def normalize_host_mcp_tool(
    tool_name: str, args: Mapping[str, Any]
) -> Optional[Tuple[str, Mapping[str, Any]]]:
    """Resolve a lazy or eager Antigravity call to its BBX subcommand and arguments."""
    arguments = args
    if tool_name == "call_mcp_tool":
        server = args.get("ServerName", args.get("serverName"))
        name = args.get("ToolName", args.get("toolName"))
        if not _is_bbx_mcp_server(server) or not isinstance(name, str):
            return None
        subcommand = subcommand_from_mcp_tool(name)
        arguments = args.get("Arguments", args.get("arguments", {}))
    else:
        subcommand = subcommand_from_mcp_tool(tool_name)
        if subcommand is None:
            server, separator, name = tool_name.rpartition("_" + MCP_TOOL_PREFIX)
            if not separator or not _is_bbx_mcp_server(server):
                return None
            subcommand = subcommand_from_mcp_tool(MCP_TOOL_PREFIX + name)
    if subcommand is None:
        return None
    if isinstance(arguments, str):
        try:
            arguments = load_json_strict(arguments, phase="mcp")
        except BbxError as exc:
            raise ValueError(f"BBX MCP arguments must be a valid JSON object ({exc.code})") from exc
    if not isinstance(arguments, Mapping):
        raise ValueError("BBX MCP arguments must be a JSON object")
    return subcommand, _strip_host_mcp_meta(arguments)


def _mcp_option_key(flag: str) -> str:
    return flag[2:].replace("-", "_")


def _slice_spec_properties(*, for_patch: bool = False) -> dict[str, Any]:
    verify = _MCP_VERIFY_CMD_DESCRIPTION
    if not for_patch:
        verify = "Omit to inherit top-level verify_cmd. " + verify
    properties = {
        "intent": {
            "type": "string",
            "description": "Omit by default when a single slice covers the task. Pass <=300 chars only to assign "
                           "this slice's specific module boundary.",
        },
        "scope": {
            "type": "object",
            "additionalProperties": False,
            "required": list(_SCOPE_KEYS) if for_patch else ["allowed"],
            "properties": {key: {"type": "array", "items": {"type": "string"}} for key in _SCOPE_KEYS},
        },
        "context_refs": {
            "type": "array", "items": {"type": "string"}, "description": _CONTEXT_REFS_DESCRIPTION,
        },
        "edits": {
            "type": "array", "minItems": 1, "items": batch_edit_item_schema(require_all=False),
            "description": ("Include the full scope (allowed and protected) in the same patch. "
                            "Changed edits require a new run." if for_patch else
                            "Apply directly without a worker turn. Omit to request worker edits."),
        },
        "verify_cmd": {"type": "string", "description": verify},
        "effort": {"type": "string", "enum": list(WORKER_REASONING_EFFORTS)},
    }
    if not for_patch:
        properties["read_pins"] = {
            "type": "array", "items": {"type": "string"},
            "description": "Optional repository-relative file paths pinned by Git blob OID until wait absorption.",
        }
    return properties


def _mcp_option_schema(opt: OptionSpec) -> dict[str, Any]:
    if not opt.takes_value:
        return {"type": "boolean"}
    if opt.flag == "--slices":
        return {
            "type": "array",
            "description": "Omit for single-slice runs. Each slice holds an exclusive write lease (X) "
                           "on its path patterns. Parallel slices require disjoint write scopes, including new "
                           "files. For edits to different sections of the same file, use bbx_wait to absorb "
                           "one edit before submitting the next. "
                           "Slices inherit branch snapshot plan/goal, blocking prior_review, protect, and "
                           "top-level verify_cmd.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["slice_id", "scope"],
                "properties": {"slice_id": {"type": "string"}, **_slice_spec_properties()},
            },
        }
    if opt.flag == "--findings":
        fields = ["code", "summary", "action"]
        return {
            "type": "array",
            "items": {
                "type": "object",
                "required": fields,
                "properties": {field: {"type": "string"} for field in fields},
            },
        }
    if opt.flag in _STRING_LIST_OPTIONS:
        return {"type": "array", "items": {"type": "string"}}
    if opt.flag == "--patch":
        return {"type": "object", "additionalProperties": False, "properties": _slice_spec_properties(for_patch=True)}
    if opt.flag == "--verify-cmd":
        return {"type": "string", "description": _MCP_VERIFY_CMD_DESCRIPTION}
    schema: dict[str, Any] = {"type": "string"}
    if opt.flag in _MCP_INTEGER_OPTIONS:
        schema["type"] = ["string", "integer"]
    elif opt.flag in _MCP_NUMBER_OPTIONS:
        schema["type"] = ["string", "number"]
    if opt.choices:
        schema["enum"] = list(opt.choices)
    if opt.default is not None:
        schema["default"] = opt.default
    return schema


def build_mcp_tool_schemas() -> list[dict[str, Any]]:
    """Build MCP tool definitions from the exposed CLI subcommands."""
    tools = []
    for subcommand in MCP_EXPOSED_SUBCOMMANDS:
        spec = BBX_SUBCOMMANDS[subcommand]
        properties: dict[str, Any] = {}
        required = []
        for name, is_required in _positional_specs(spec):
            properties[name] = {"type": "string"}
            if name == "repo":
                properties[name]["description"] = {
                    "branch": "Absolute host main repository path.",
                    "review": "Absolute host main repository path.",
                    "exec": "Absolute host repository or registered child worktree path.",
                    "consult": "Absolute host repository path. Omit or pass '.' to use the host workspace.",
                }.get(subcommand, "Absolute host repository path.")
                if spec.mcp_repo_default is not None:
                    properties[name]["default"] = spec.mcp_repo_default
                    continue
            if is_required:
                required.append(name)
        for opt in spec.options:
            if not opt.mcp_exposed:
                continue
            name = _mcp_option_key(opt.flag)
            properties[name] = _mcp_option_schema(opt)
            if description := _MCP_OPTION_DESCRIPTIONS.get(subcommand, {}).get(opt.flag):
                properties[name]["description"] = description
            if opt.required:
                required.append(name)
        schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        if subcommand == "branch":
            schema["allOf"] = [{"anyOf": [{"required": ["plan"]}, {"required": ["goal"]}]}]
        elif subcommand == "delegate":
            properties["allow"]["minItems"] = 1
            variants = []
            for action, (mandatory, optional) in _DELEGATE_OPTIONS.items():
                allowed = {key: {} for key in required}
                allowed.update({_mcp_option_key(flag): {} for flag in (*mandatory, *optional)})
                allowed["action"] = {"enum": [action]}
                if action == "open":
                    reserved = "".join(f"[{c}{c.upper()}]" if c.isalpha() else c for c in DELEGATION_BRANCH_SEP)
                    allowed["branch"] = {"not": {"pattern": reserved}}
                variants.append({
                    "properties": allowed, "additionalProperties": False,
                    "required": ["action", *(_mcp_option_key(flag) for flag in mandatory)],
                })
            schema["allOf"] = [{"oneOf": variants}]
        elif any(opt.mutex_group == "prompt" for opt in spec.options):
            schema["allOf"] = [{"oneOf": [{"required": ["prompt"]}, {"required": ["prompt_text"]}]}]
        tools.append({
            "name": mcp_tool_name(subcommand),
            "description": _MCP_TOOL_DESCRIPTIONS[subcommand],
            "inputSchema": schema,
        })
    return tools


def _require_absolute_host_path(key: str, value: Any) -> None:
    if not isinstance(value, str) or "\x00" in value or not Path(value).is_absolute():
        raise ValueError(f"{key} requires an absolute host path")


def bind_mcp_workspace(
    subcommand: str, arguments: Mapping[str, Any], workspace: str,
) -> Mapping[str, Any]:
    """Bind only the declared repo default, leaving explicit operands for normal validation."""
    default = BBX_SUBCOMMANDS[subcommand].mcp_repo_default
    if default is None or arguments.get("repo", default) != default:
        return arguments
    _require_absolute_host_path("workspace", workspace)
    return {**arguments, "repo": str(Path(workspace) / default)}


def _validate_mcp_slice(flag: str, value: dict, *, for_patch: bool = False) -> None:
    properties = _slice_spec_properties(for_patch=for_patch)
    if not for_patch:
        properties["slice_id"] = {"type": "string"}
        if not {"slice_id", "scope"} <= value.keys():
            raise ValueError(f"{flag} requires slice_id and scope")
    if unknown := value.keys() - properties.keys():
        raise ValueError(f"{flag} contains unknown fields: {', '.join(sorted(map(str, unknown)))}")
    for key, raw in value.items():
        schema = properties[key]
        if key == "scope":
            if not isinstance(raw, dict) or raw.keys() - set(_SCOPE_KEYS) or any(
                not isinstance(paths, list) or any(not isinstance(path, str) for path in paths)
                for paths in raw.values()
            ) or not set(schema["required"]) <= raw.keys():
                raise ValueError(f"{flag} has invalid scope")
        elif key in ("edits", "context_refs"):
            continue  # Already validated with the raw CLI and decoded stdin inputs.
        elif schema["type"] == "array":
            parse_string_list_option(f"{flag}.{key}", raw if isinstance(raw, list) else None)
        elif not isinstance(raw, str) or ("enum" in schema and raw not in schema["enum"]):
            raise ValueError(f"{flag}.{key} requires a valid string")


def _encode_mcp_option(opt: OptionSpec, value: Any) -> str:
    if opt.flag in _JSON_OPTIONS:
        if error := _json_option_error(opt.flag, value):
            raise ValueError(error)
        if opt.flag == "--slices":
            for item in value:
                _validate_mcp_slice(opt.flag, item)
        elif opt.flag == "--patch":
            _validate_mcp_slice(opt.flag, value, for_patch=True)
        try:
            return dumps_strict(value, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"{opt.flag} requires a JSON value") from exc
    if opt.file_operand:
        _require_absolute_host_path(opt.flag, value)
    if isinstance(value, str):
        return value
    if opt.flag in _MCP_INTEGER_OPTIONS and type(value) is int:
        return str(value)
    if opt.flag in _MCP_NUMBER_OPTIONS and type(value) in (int, float) and isfinite(value):
        return str(value)
    raise ValueError(f"{opt.flag} requires a string value")


def _mcp_positionals(spec: SubcommandSpec, arguments: Mapping[str, Any]) -> list[str]:
    positionals = []
    for name, required in _positional_specs(spec):
        default = spec.mcp_repo_default if name == "repo" else None
        if name not in arguments and default is None:
            if required:
                raise ValueError(f"{spec.name} requires {name}")
            positionals.append("")
            continue
        value = arguments.get(name, default)
        if name == "repo" and (default is None or value != default):
            _require_absolute_host_path(name, value)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} requires a nonempty string")
        positionals.append(value)
    return positionals


def mcp_args_to_cli_argv(
    subcommand: str, arguments: Mapping[str, Any], *, stdin_threshold_bytes: int | None = None
) -> Tuple[list[str], Optional[str]]:
    """Default to stdin for patches and for slices or prompts over 64 KiB."""
    if subcommand not in MCP_EXPOSED_SUBCOMMANDS:
        raise ValueError(f"Unknown BBX MCP subcommand: {subcommand}")
    arguments = _strip_host_mcp_meta(arguments)
    spec = BBX_SUBCOMMANDS[subcommand]
    option_specs = {_mcp_option_key(opt.flag): opt for opt in spec.options if opt.mcp_exposed}
    unknown = arguments.keys() - option_specs.keys() - {name for name, _ in _positional_specs(spec)}
    if unknown:
        raise ValueError(f"Unknown {subcommand} MCP arguments: {', '.join(sorted(unknown))}")

    positionals = _mcp_positionals(spec, arguments)
    options: dict[str, str] = {}
    stdin_payload = None
    for key, opt in option_specs.items():
        if key not in arguments:
            continue
        value = arguments[key]
        if not opt.takes_value:
            if not isinstance(value, bool):
                raise ValueError(f"{opt.flag} requires a boolean")
            if value:
                options[opt.flag] = ""
            elif opt.mutex_group == "multi_agent":
                options["--no-multi-agent"] = ""
            continue
        if opt.flag == "--findings" and isinstance(value, list) and not value:
            continue
        encoded = _encode_mcp_option(opt, value)
        if opt.flag in ("--patch", "--slices", "--prompt-text"):
            threshold = stdin_threshold_bytes
            if threshold is None and opt.flag != "--patch":
                threshold = 65536
            if threshold is None or encoded == "-" or len(encoded.encode("utf-8")) > threshold:
                stdin_payload, encoded = encoded, "-"
        options[opt.flag] = encoded

    if error := _option_rules_error(subcommand, options, positionals):
        raise ValueError(error)
    for flag in _STRING_LIST_OPTIONS:
        if flag in options and (error := _string_list_error(flag, arguments[_mcp_option_key(flag)])):
            raise ValueError(error)
    argv = [subcommand]
    argv.extend(f"{opt.flag}={options[opt.flag]}" if opt.takes_value else opt.flag
                for opt in spec.options if opt.flag in options)
    while positionals and not positionals[-1]:
        positionals.pop()
    if positionals:
        argv.extend(("--", *positionals))
    return argv, stdin_payload


def extract_mcp_host_path_access(subcommand: str, arguments: Mapping[str, Any]) -> list[tuple[str, bool]]:
    """Return host paths paired with whether the tool writes to them."""
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return []
    keys = [name for name, _ in _positional_specs(spec) if name == "repo"]
    keys.extend(_mcp_option_key(opt.flag) for opt in spec.options if opt.file_operand)
    paths = []
    for key in keys:
        default = spec.mcp_repo_default if key == "repo" else None
        if isinstance(value := arguments.get(key, default), str):
            paths.append((value, key == "out"))
            if key == "out" and value.strip():
                paths.append((f"{value}.partial", True))

    def add_references(source: object) -> None:
        if isinstance(source, Mapping):
            for name in ("plan", "prior_review"):
                if isinstance(reference := source.get(name), str):
                    paths.append((reference, False))

    if subcommand == "submit" and isinstance(slices := arguments.get("slices"), list):
        for item in slices:
            if isinstance(item, Mapping):
                add_references(item)
                add_references(item.get("spec"))
    elif subcommand == "update-spec":
        add_references(arguments.get("patch"))
    return paths


def extract_mcp_verify_cmds(subcommand: str, arguments: Mapping[str, Any]) -> list[str]:
    """Return explicitly supplied verification commands and branch gates."""
    commands = []
    if subcommand == "submit":
        if isinstance(cmd := arguments.get("verify_cmd"), str):
            commands.append(cmd)
        slices = arguments.get("slices")
        if isinstance(slices, list):
            for item in slices:
                if isinstance(item, Mapping):
                    for source in (item, item.get("spec")):
                        if isinstance(source, Mapping) and isinstance(cmd := source.get("verify_cmd"), str) and cmd.strip():
                            commands.append(cmd)
    elif subcommand == "update-spec":
        patch = arguments.get("patch")
        if isinstance(patch, Mapping) and isinstance(cmd := patch.get("verify_cmd"), str):
            commands.append(cmd)
    elif subcommand in {"branch", "delegate", "review"} and isinstance(cmd := arguments.get("gate"), str):
        commands.append(cmd)
    return commands
