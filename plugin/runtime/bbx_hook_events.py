#!/usr/bin/env python3
"""Classify host lifecycle events and project safe telemetry metadata."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import math
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guards.bbx_cli_spec import BBX_SUBCOMMANDS, is_bbx_help_argv, parse_bbx_subcommand_args
from guards.defaults import MODEL_NAME_PATTERN
from guards.shell_guard import extract_script_command, trusted_bbx_argv

VALID_COMPONENTS = {
    "plugin_hook", "codex_bridge", "worktree", "verify_module", "assemble_candidate",
    "prepare_candidate", "promote_candidate", "session_lifecycle", "other",
    "codex_net_gateway", "publish_release",
}

VALID_ANOMALY_TYPES = {
    "NONE", "SUBAGENT_GUARD_DENY", "TOOL_EXEC_ERROR", "GATE_NONZERO_EXIT", "CODEX_UPSTREAM_TIMEOUT",
    "SESSION_ERROR_STOP", "RECAST_ROUND", "ASTRA_ESCALATION",
    "SOL_COMPACTION_ESCALATION", "APPROVAL_GRAYZONE_ESCALATION",
}

VALID_ACTIONS = {
    "run_command", "read_tool", "edit_tool", "subagent_tool", "deny_locked_tool", "autopilot_recommended",
    "recast_notes_written", "recast_worktree", "sol_worker_run", "astra_worker_run",
    "reviewer_run", "plan_audit_run", "patrol_run", "pool_probe", "render_receipt", "squad_lead_run", "agile_land",
    "child_create", "stage_agile", "land_batch", "child_merge", "salvage_steps", "batch_init",
    "stop_no_tool_call", "stop_error", "stop_user_canceled", "stop_max_invocations", "stop_other", "other_tool",
}

PROBE_COUNTERS = {
    "output_tokens", "input_tokens", "cached_input_tokens", "compaction_count",
    "subagent_spawns", "approval_green", "approval_red", "approval_gray", "suppressed_output_bytes",
}
PROBE_NUMBERS = {"spawn_ms", "tok_per_sec", "cache_hit_rate"}
PROBE_ENUMS = {
    "requested_tier": {"fast", "ultrafast", "default", "flex", "unknown"},
    "resolved_tier": {"fast", "ultrafast", "default", "flex", "unknown"},
    "effort": {"low", "medium", "high", "xhigh", "max"},
}
MODEL_NAME_RE = re.compile(MODEL_NAME_PATTERN)
EVENT_ID_PATTERN = r"evt_[0-9]{8}_[a-f0-9]{12}"
INTENT_SOURCE_KINDS = frozenset({"user_confirmed", "autopilot_accepted", "chief_summarized", "none"})
MERGE_COUNTERS = ("runs_landed", "runs_unlanded", "reviews_bound")
MERGE_FLAGS = ("instance_bound", "pending_reentry")
_RELEASE = re.compile(
    r"^(?:(?:please\s+)?(?:proceed|go ahead|(?:start|begin) (?:work|implementation)|"
    r"(?:implement|execute) (?:it|the plan))\b|"
    r"(?:i )?approve(?:d)?(?: (?:the|this) (?:implementation )?plan)?[.!]?$|"
    r"(?:请|我|可以)?(?:确认(?:放行|开工|执行)|放行|(?:直接)?(?:开始吧|开工|开始(?:执行|实施|工作))|继续执行|"
    r"按(?:当前|新|此|这个)?(?:计划|方案)(?:执行|实施|开工))|"
    r"(?:我)?批准(?:(?:(?:此|该|这个)?(?:实施)?(?:计划|方案))?[。！]?$|"
    r"按(?:当前|新|此|该|这个|修订(?:的)?)?[^\n?？]{0,40}(?:计划|方案)[^\n?？]{0,40}(?:执行|实施|启动|开工)))",
    re.I,
)
_DEFERRED_RELEASE = re.compile(
    r"^(?:please\s+)?(?:proceed|go ahead)\b.*(?:\b(?:if|when|after|once)\b|"
    r"\bwith (?:the )?(?:planning|design|discussion)\b)", re.I,
)


def safe_model_name(value: object) -> str:
    return value if isinstance(value, str) and MODEL_NAME_RE.fullmatch(value) else ""


def project_probe_metrics(metrics: object, *, include_model: bool = True) -> dict:
    if not isinstance(metrics, dict):
        return {}
    result = {}
    for key in PROBE_COUNTERS:
        value = metrics.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            result[key] = value
    for key in PROBE_NUMBERS:
        value = metrics.get(key)
        if type(value) in (int, float) and 0 <= value <= 2**63 - 1 and math.isfinite(value):
            result[key] = value
    for key, options in PROBE_ENUMS.items():
        value = metrics.get(key)
        if isinstance(value, str) and value in options:
            result[key] = value
    if type(metrics.get("pool_hit")) is bool:
        result["pool_hit"] = metrics["pool_hit"]
    if include_model and (model := safe_model_name(metrics.get("model"))):
        result["model"] = model
    return result


def project_merge_telemetry(payload: object) -> dict:
    if not isinstance(payload, dict):
        return {}
    result = {}
    kind = payload.get("intent_source_kind")
    if type(kind) is str and kind in INTENT_SOURCE_KINDS:
        result["intent_source_kind"] = kind
    for key in MERGE_COUNTERS:
        value = payload.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
    for key in MERGE_FLAGS:
        value = payload.get(key)
        if type(value) is bool:
            result[key] = value
    return result


def to_outbound_allowlist_record(event: dict) -> dict:
    """Strict allowlist projection: zero raw text, zero paths, zero secrets can pass through."""
    def enum(key, options, default):
        value = event.get(key)
        return value if isinstance(value, str) and value in options else default

    def pattern(key, expression, default=""):
        value = event.get(key)
        return value if isinstance(value, str) and re.fullmatch(expression, value) else default

    def integer(key):
        value = event.get(key)
        return value if type(value) is int and -(2**63) <= value < 2**63 else 0

    projected = {
        "event_id": pattern("event_id", EVENT_ID_PATTERN),
        "ts_minute": pattern("ts_minute", r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z"),
        "repo_hash": pattern("repo_hash", r"repo_[a-f0-9]{12}", "unknown"),
        "component": enum("component", VALID_COMPONENTS, "other"),
        "action": enum("action", VALID_ACTIONS, "other_tool"),
        "exit_code": integer("exit_code"),
        "anomaly_type": enum("anomaly_type", VALID_ANOMALY_TYPES, "TOOL_EXEC_ERROR"),
        "duration_ms": integer("duration_ms"),
    }
    if "metrics" in event:
        projected["metrics"] = project_probe_metrics(event["metrics"], include_model=False)
    if "merge_telemetry" in event:
        projected["merge_telemetry"] = project_merge_telemetry(event["merge_telemetry"])
    return projected


def canonical_alert_code(component: str, anomaly_type: str) -> str:
    comp = component if isinstance(component, str) and component in VALID_COMPONENTS else "other"
    atype = anomaly_type if isinstance(anomaly_type, str) and anomaly_type in VALID_ANOMALY_TYPES else "TOOL_EXEC_ERROR"
    return f"{comp.upper()}__{atype.upper()}"[:48]


def default_severity(anomaly_type: str) -> str:
    return "HIGH" if anomaly_type in (
        "SESSION_ERROR_STOP", "GATE_NONZERO_EXIT", "CODEX_UPSTREAM_TIMEOUT", "SUBAGENT_GUARD_DENY",
    ) else "MEDIUM"


def compact_line(value: str, limit: int = 500) -> str:
    """Collapse whitespace and discard non-printing controls before displaying local text."""
    printable = "".join(char for char in value if char.isprintable() or char.isspace())
    return " ".join(printable.split())[:limit].rstrip()


SUBAGENT_READONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
}
DIRECT_EDIT_TOOLS = {
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}


def _map_tool_to_enum_action(tool_name: str) -> str:
    if tool_name == "run_command":
        return "run_command"
    if tool_name in SUBAGENT_READONLY_TOOLS:
        return "read_tool"
    if tool_name in DIRECT_EDIT_TOOLS:
        return "edit_tool"
    if tool_name in ("invoke_subagent", "define_subagent", "manage_subagents", "send_message"):
        return "subagent_tool"
    return "other_tool"


def _map_stop_reason_to_enum_action(term_reason: str) -> str:
    low = (term_reason or "").strip().lower()
    mapping = {
        "no_tool_call": "stop_no_tool_call",
        "error": "stop_error",
        "user_canceled": "stop_user_canceled",
        "max_invocations": "stop_max_invocations",
    }
    return mapping.get(low, "stop_other")


SCRIPT_COMPONENTS = {
    "bbx.py": "worktree",
    "publish-plugin-release.sh": "publish_release",
}


_BRIDGE_TIMEOUT_REASONS = {
    "upstream_network_errors", "app_server_timeout", "pool_response_timeout", "wall_clock_exceeded",
    "idle_timeout", "tool_deadlock_timeout",
}


def classify_bridge_outcome(rc, err_str="", *, reason=None) -> tuple[bool, str]:
    if rc == 0:
        return False, "NONE"
    if rc == 73:
        return True, "APPROVAL_GRAYZONE_ESCALATION"
    if rc == 79:
        return True, "SOL_COMPACTION_ESCALATION"
    if reason is None and isinstance(err_str, str):
        reason = _decode_bbx_json_result(err_str).get("reason")
        if reason is None and re.fullmatch(r"[a-z]+(?:_[a-z0-9]+)+", err_str):
            reason = err_str
    if isinstance(reason, str) and reason:
        kind = "CODEX_UPSTREAM_TIMEOUT" if reason in _BRIDGE_TIMEOUT_REASONS else "GATE_NONZERO_EXIT"
        return True, kind
    if rc == 75 or "CODEX_UPSTREAM_TIMEOUT" in (err_str or ""):
        return True, "CODEX_UPSTREAM_TIMEOUT"
    return True, "GATE_NONZERO_EXIT"


def post_tool_exit(response, payload_exit):
    return response.get("exitCode", payload_exit) if isinstance(response, dict) else payload_exit


def _decode_bbx_json_result(response: object) -> dict:
    if isinstance(response, dict):
        response = response.get("stdout", response.get("output"))
    if not isinstance(response, str) or len(response) > 2**20:
        return {}
    try:
        result = json.loads(response)
    except (ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def parse_bbx_json_result(response: object) -> dict:
    """Decode a single successful BBX stdout object after the caller verifies the invocation."""
    result = _decode_bbx_json_result(response)
    return result if result.get("ok") is True and "help" not in result else {}


def has_bbx_preflight_event(response: object) -> bool:
    """Recognize the event ID returned by a trusted BBX command's failed preflight."""
    result = _decode_bbx_json_result(response)
    event_id = result.get("preflight_event_id")
    return (result.get("ok") is False and result.get("phase") == "preflight"
            and isinstance(event_id, str) and re.fullmatch(EVENT_ID_PATTERN, event_id) is not None)


def user_message_text(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("content", value.get("text", value.get("message")))
    if isinstance(value, list):
        return "\n".join(block["text"] for block in value if isinstance(block, dict)
                         and block.get("type") in ("text", "input_text")
                         and isinstance(block.get("text"), str))
    return value if isinstance(value, str) else ""


def user_intent_evidence(raw: bytes, ref: str, *, confirmed: bool = False) -> dict:
    text = raw.decode("utf-8").strip()
    if not text:
        return {}
    if not confirmed:
        first_line = text.split("\n", 1)[0].rstrip()
        if (not _RELEASE.match(first_line) or first_line.endswith(("?", "？"))
                or _DEFERRED_RELEASE.match(first_line)):
            return {}
    return {"kind": "user_confirmed", "ref": ref, "digest": hashlib.sha256(raw).hexdigest(),
            "excerpt": text[:1200]}


def transcript_user_entries(tail: bytes, offset: int):
    """Yield user turns newest first with their byte positions in the JSONL file."""
    lines = tail.splitlines(keepends=True)
    position = offset + len(tail)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        position -= len(line)
        if index == 0 and offset:
            break  # The bounded read may have begun in the middle of this line.
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        message = row.get("message")
        if row.get("role") == "user" or (row.get("role") is None and row.get("type") == "USER_INPUT"):
            yield row, position
        elif (row.get("type") in (None, "message", "user") and isinstance(message, dict)
              and message.get("role") == "user"):
            yield message, position


def post_tool_diagnostic(response):
    values = (response.get(key) for key in ("stderr", "error", "output", "message")) if isinstance(
        response, dict
    ) else (response,)
    return next((text[:4096] for value in values if isinstance(value, str) and (text := value.strip())), "")


def _classify_bbx_command(argv):
    if len(argv) < 2 or is_bbx_help_argv(argv):
        return "worktree", "run_command"
    subcommand = argv[1]
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return "worktree", "run_command"
    options, operands = parse_bbx_subcommand_args(subcommand, argv[2:])
    required = int(spec.repo) + sum(required for _, required in spec.positionals)
    maximum = int(spec.repo) + len(spec.positionals)
    if options is None or not required <= len(operands) <= maximum or any(
        opt.required and opt.flag not in options for opt in spec.options
    ):
        return "worktree", "run_command"
    groups = {opt.mutex_group for opt in spec.options if opt.mutex_group}
    if any(
        sum(opt.mutex_group == group and opt.flag in options for opt in spec.options) != 1
        for group in groups
    ):
        return "worktree", "run_command"
    if subcommand == "run":
        backend = options.get("--backend", "codex")
        tier = options.get("--tier", "sol" if backend == "codex" else backend)
        if backend in ("codex", "sol", "astra") and tier in ("sol", "astra"):
            return "codex_bridge", f"{tier}_worker_run"
    if subcommand == "review":
        if options.get("--mode") == "plan-audit":
            return "codex_bridge", "plan_audit_run"
        return "codex_bridge", "reviewer_run"
    if subcommand == "probe":
        return "codex_bridge", "pool_probe"
    return "worktree", {
        "child-create": "child_create", "stage": "stage_agile", "land-batch": "land_batch",
        "merge-main": "child_merge", "recast": "recast_worktree", "batch-init": "batch_init",
    }.get(subcommand, "run_command")


def classify_post_tool(
    tool_name: str, args: dict, err_str: str, reported_exit=None, *, cwd: str | None = None,
) -> tuple[str, str, int, bool, str]:
    err_str = err_str or ""
    if type(reported_exit) is int:
        rc = reported_exit
    else:
        match = re.search(r"exit (?:status |code )?(\d+)", err_str, re.I)
        rc = int(match.group(1)) if match else 0
        if not rc and err_str:
            rc = 1

    comp = "other"
    act = _map_tool_to_enum_action(tool_name)
    if tool_name == "invoke_subagent" and args.get("TypeName") == "bbx-squad-lead":
        act = "squad_lead_run"

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("commandline") or "")
        argv = trusted_bbx_argv(cmd, cwd) if cwd is not None else []
        if not argv:
            argv = extract_script_command(cmd, SCRIPT_COMPONENTS)
        if argv:
            comp = SCRIPT_COMPONENTS[argv[0]]
            if argv[0] == "bbx.py":
                comp, act = _classify_bbx_command(argv)

    if rc == 0 and tool_name in DIRECT_EDIT_TOOLS:
        path_arg = str(args.get("Path") or args.get("TargetFile") or "")
        if path_arg.endswith("recast-notes.md"):
            comp, act = "worktree", "recast_notes_written"

    if comp == "codex_bridge":
        anomaly, kind = classify_bridge_outcome(rc, err_str)
    elif rc == 0 or comp == "other":
        anomaly, kind = False, "NONE"
    else:
        anomaly, kind = True, "GATE_NONZERO_EXIT"
    return comp, act, rc, anomaly, kind
