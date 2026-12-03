"""Project local event records into fixed, path-free metadata."""

from collections.abc import Mapping
import re
from typing import Any

from contracts.ledger_contract import VALID_ACTIONS, VALID_ANOMALY_TYPES, VALID_COMPONENTS
from contracts.runner_contract import VALID_REASONING_EFFORTS, VALID_TOOL_KINDS

_MAX_INT = 2**63 - 1
_COUNTERS = (
    "input_tokens", "output_tokens", "cached_input_tokens", "compaction_count",
    "subagent_spawns", "approval_green", "approval_red", "approval_gray", "suppressed_output_bytes",
    "step_count", "batch_wall_ms", "critical_path_ms", "coordinator_wakeups",
    "auto_healed_slices", "loop_breakers_tripped",
)
_MEASUREMENTS = ("spawn_ms", "tok_per_sec", "cache_hit_rate", "elapsed_sec", "parallel_speedup_ratio")
_TIERS = frozenset({"fast", "ultrafast", "default", "flex", "unknown"})
_PROBE_ENUMS = {
    "requested_tier": _TIERS,
    "resolved_tier": _TIERS,
    "effort": frozenset(VALID_REASONING_EFFORTS),
    "last_tool_kind": VALID_TOOL_KINDS,
}
_MERGE_COUNTERS = ("runs_landed", "runs_unlanded", "reviews_bound")
_MERGE_FLAGS = ("instance_bound", "pending_reentry")
_INTENT_SOURCES = frozenset({"user_confirmed", "autopilot_accepted", "chief_summarized", "none"})


def enum_value(value: object, options: frozenset[str], default: str) -> str:
    return value if type(value) is str and value in options else default


def anomaly_code(value: object, is_anomaly: object) -> str:
    code = enum_value(value, VALID_ANOMALY_TYPES, "NONE")
    if is_anomaly is False:
        return "NONE"
    if is_anomaly is True and code == "NONE":
        return "TOOL_EXEC_ERROR"
    return code


def _pattern(value: object, expression: str, default: str = "") -> str:
    return value if type(value) is str and re.fullmatch(expression, value) else default


def _integer(value: object, minimum: int) -> int:
    return value if type(value) is int and minimum <= value <= _MAX_INT else 0


def _counters(values: Mapping, keys: tuple[str, ...]) -> dict:
    return {key: value for key in keys if type(value := values.get(key)) is int and 0 <= value <= _MAX_INT}


def _probe_metrics(values: Mapping) -> dict:
    result = _counters(values, _COUNTERS)
    for key in _MEASUREMENTS:
        value = values.get(key)
        if type(value) in (int, float) and 0 <= value <= _MAX_INT:
            result[key] = value
    for key, options in _PROBE_ENUMS.items():
        if value := enum_value(values.get(key), options, ""):
            result[key] = value
    if type(values.get("pool_hit")) is bool:
        result["pool_hit"] = values["pool_hit"]
    return result


def _merge_metrics(values: Mapping) -> dict:
    result = _counters(values, _MERGE_COUNTERS)
    for key in _MERGE_FLAGS:
        if type(values.get(key)) is bool:
            result[key] = values[key]
    if kind := enum_value(values.get("intent_source_kind"), _INTENT_SOURCES, ""):
        result["intent_source_kind"] = kind
    return result


def to_outbound_allowlist_record(event: Mapping[str, Any]) -> dict[str, Any]:
    """Return only enumerations, validated identifiers, timestamps and numeric measurements."""
    record = {
        "event_id": _pattern(event.get("event_id"), r"evt_[0-9]{8}_[a-f0-9]{12}"),
        "ts_minute": _pattern(event.get("ts_minute"), r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z"),
        "repo_hash": _pattern(event.get("repo_hash"), r"repo_[a-f0-9]{12}", "unknown"),
        "component": enum_value(event.get("component"), VALID_COMPONENTS, "other"),
        "action": enum_value(event.get("action"), VALID_ACTIONS, "other_tool"),
        "exit_code": _integer(event.get("exit_code"), -2**63),
        "duration_ms": _integer(event.get("duration_ms"), 0),
        "anomaly_type": anomaly_code(event.get("anomaly_type"), event.get("is_anomaly")),
    }
    if isinstance(metrics := event.get("metrics"), Mapping):
        record["metrics"] = _probe_metrics(metrics)
    if isinstance(merge := event.get("merge_telemetry"), Mapping):
        record["merge_telemetry"] = _merge_metrics(merge)
    return record
