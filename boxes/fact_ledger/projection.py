"""Project local event records into fixed, path-free metadata."""

from collections.abc import Mapping
import re
from typing import Any

from contracts.ports.ledger_contract import VALID_ACTIONS, VALID_ANOMALY_TYPES, VALID_COMPONENTS, VALID_PROVIDERS
from contracts.policies.model_policy import VALID_REASONING_EFFORTS, VALID_SERVICE_TIERS
from contracts.ports.runner_contract import VALID_TOOL_KINDS
from vocab import COMMIT_OID_RE

_MAX_INT = 2**63 - 1
_COUNTERS = (
    "input_tokens", "output_tokens", "cached_input_tokens", "compaction_count",
    "subagent_spawns", "approval_green", "approval_red",
    "step_count", "batch_wall_ms", "critical_path_ms", "coordinator_wakeups",
    "auto_healed_slices", "loop_breakers_tripped", "partial_output_bytes",
)
_MEASUREMENTS = {
    "tok_per_sec": _MAX_INT,
    "cache_hit_rate": 1,
    "elapsed_sec": _MAX_INT,
    "idle_for_sec": _MAX_INT,
    "parallel_speedup_ratio": _MAX_INT,
}
_TIERS = frozenset(VALID_SERVICE_TIERS)
_PROBE_ENUMS = {
    "requested_tier": _TIERS,
    "resolved_tier": _TIERS,
    "effort": frozenset(VALID_REASONING_EFFORTS),
    "last_tool_kind": VALID_TOOL_KINDS,
}


def enum_value(value: object, options: frozenset[str], default: str) -> str:
    return value if type(value) is str and value in options else default


def anomaly_code(value: object, is_anomaly: object) -> str:
    code = enum_value(value, VALID_ANOMALY_TYPES, "NONE")
    if is_anomaly is False:
        return "NONE"
    if is_anomaly is True and code == "NONE":
        return "TOOL_EXEC_ERROR"
    return code


def _pattern(value: object, expression: str | re.Pattern[str], default: str = "") -> str:
    return value if type(value) is str and re.fullmatch(expression, value) else default


def _integer(value: object, minimum: int) -> int:
    return value if type(value) is int and minimum <= value <= _MAX_INT else 0


def _counters(values: Mapping, keys: tuple[str, ...]) -> dict:
    return {key: value for key in keys if type(value := values.get(key)) is int and 0 <= value <= _MAX_INT}


def _probe_metrics(values: Mapping) -> dict:
    result = _counters(values, _COUNTERS)
    for key, maximum in _MEASUREMENTS.items():
        value = values.get(key)
        if type(value) in (int, float) and 0 <= value <= maximum:
            result[key] = value
    for key, options in _PROBE_ENUMS.items():
        if value := enum_value(values.get(key), options, ""):
            result[key] = value
    return result


def _merge_metadata(values: Mapping, component: str, action: str) -> dict[str, str]:
    verified_sha = _pattern(values.get("verified_sha"), COMMIT_OID_RE).lower()
    if not verified_sha:
        return {}
    if (component, action) == ("worktree_occ", "merge_main"):
        return {"verified_sha": verified_sha}
    if component == "runtime_hook" and action in {"merge_main", "post_tool_bbx"}:
        subcommand = values.get("subcommand")
        if type(subcommand) is str and subcommand == "merge-main":
            return {"verified_sha": verified_sha, "subcommand": subcommand}
    return {}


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
    if provider := enum_value(event.get("provider"), VALID_PROVIDERS, ""):
        record["provider"] = provider
    if isinstance(metrics := event.get("metrics"), Mapping):
        projected = _probe_metrics(metrics)
        if provider == "agy" and record["action"] == "agy_response":
            projected.update(_counters(metrics, ("reasoning_tokens", "response_duration_ms")))
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "response_duration_ms"):
                if key in metrics and metrics[key] is None:
                    projected[key] = None
        record["metrics"] = projected
    exit_code = event.get("exit_code")
    if (
        isinstance(merge := event.get("merge_telemetry"), Mapping)
        and type(exit_code) is int and exit_code == 0 and record["anomaly_type"] == "NONE"
    ):
        if metadata := _merge_metadata(merge, record["component"], record["action"]):
            record["merge_telemetry"] = metadata
    return record
