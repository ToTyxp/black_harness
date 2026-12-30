"""Validated review policy schema and loader."""

from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Literal, Mapping, Optional, Tuple

from contracts.primitives.json_strict import loads_strict
from contracts.primitives.schema import check_keys, non_empty_str, str_tuple

REVIEW_POLICY_PATH = Path(__file__).resolve().parents[2] / "review-policy.json"
MAX_PREFLIGHT_WHITESPACE_WARNINGS = 50
ReviewMode = Literal["gate_only_skip", "incremental", "trunk_final"]
REVIEW_MODES: Tuple[str, ...] = ("gate_only_skip", "incremental", "trunk_final")
PreflightAction = Literal["block", "warn"]
_PREFLIGHT_ACTIONS = frozenset({"block", "warn"})
_REQUIRED_MODES = frozenset(REVIEW_MODES)


@dataclass(frozen=True)
class HotspotAdvisoryPolicy:
    max_file_lines: int
    max_function_cc: int
    max_items: int


@dataclass(frozen=True)
class GateExecutionPolicy:
    idle_timeout_sec: int
    wall_timeout_sec: int
    queue_timeout_sec: int
    max_host_slots: int


@dataclass(frozen=True)
class ReviewPreflightPolicy:
    protect_violation: PreflightAction
    conflict_markers: PreflightAction
    whitespace_issues: PreflightAction
    hotspot_advisory: HotspotAdvisoryPolicy
    gate_execution: GateExecutionPolicy
    full_suite_gate_commands: Tuple[str, ...]
    forbid_redundant_tests_when_full_suite: bool


@dataclass(frozen=True)
class ReviewModeSpec:
    name: ReviewMode
    llm_required: bool
    diff_scope: str
    objective_binding: str
    auto_multi_agent_min_files: Optional[int] = None
    auto_multi_agent_min_children: Optional[int] = None


@dataclass(frozen=True)
class ReviewReportSchemaSpec:
    required_fields: Tuple[str, ...]
    blocking_severities: Tuple[str, ...]


@dataclass(frozen=True)
class RepairBudget:
    window_rounds: int
    branch_max_rounds: int


@dataclass(frozen=True)
class ReviewPolicy:
    schema_version: int
    repair_budget: RepairBudget
    preflight: ReviewPreflightPolicy
    modes: Mapping[str, ReviewModeSpec]
    report_schema: ReviewReportSchemaSpec


def _positive_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"Invalid review policy {field}: expected positive integer")
    return value


def validate_gate_execution_policy(policy: GateExecutionPolicy) -> None:
    if not isinstance(policy, GateExecutionPolicy):
        raise ValueError("Invalid review policy preflight.gate_execution: expected GateExecutionPolicy")
    for field in fields(GateExecutionPolicy):
        _positive_int(getattr(policy, field.name), f"preflight.gate_execution.{field.name}")
    if policy.idle_timeout_sec > policy.wall_timeout_sec:
        raise ValueError("Invalid review policy preflight.gate_execution: idle timeout exceeds wall timeout")


def _normalize_gate(command: str) -> str:
    # Tabs are the only permitted control characters. Never join separate shell lines.
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]", command):
        return ""
    return re.sub(r"[ \t]+", " ", command.strip(" \t"))


def load_review_policy(path: Path = REVIEW_POLICY_PATH) -> ReviewPolicy:
    try:
        data = loads_strict(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to load review policy {path}: {exc}") from exc

    root = check_keys(
        data, {"schema_version", "repair_budget", "preflight", "modes", "report_schema"}, "review policy root",
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("Unsupported review policy schema_version")

    raw_budget = check_keys(
        root["repair_budget"], {"window_rounds", "branch_max_rounds"}, "review policy repair_budget",
    )
    repair_budget = RepairBudget(
        window_rounds=_positive_int(raw_budget["window_rounds"], "repair_budget.window_rounds"),
        branch_max_rounds=_positive_int(raw_budget["branch_max_rounds"], "repair_budget.branch_max_rounds"),
    )
    if repair_budget.window_rounds > repair_budget.branch_max_rounds:
        raise ValueError("Invalid review policy repair_budget: window exceeds branch limit")

    raw_pre = check_keys(
        root["preflight"],
        {
            "protect_violation",
            "conflict_markers",
            "whitespace_issues",
            "hotspot_advisory",
            "gate_execution",
            "full_suite_gate_commands",
            "forbid_redundant_tests_when_full_suite",
        },
        "review policy preflight",
    )
    for key in ("protect_violation", "conflict_markers", "whitespace_issues"):
        if not isinstance(raw_pre[key], str) or raw_pre[key] not in _PREFLIGHT_ACTIONS:
            raise ValueError(f"Invalid review policy preflight.{key}: {raw_pre[key]!r}")
    if not isinstance(raw_pre["forbid_redundant_tests_when_full_suite"], bool):
        raise ValueError("Invalid review policy preflight.forbid_redundant_tests_when_full_suite")
    raw_hotspot = check_keys(
        raw_pre["hotspot_advisory"], {"max_file_lines", "max_function_cc", "max_items"},
        "review policy preflight.hotspot_advisory",
    )
    raw_gate = check_keys(
        raw_pre["gate_execution"], {field.name for field in fields(GateExecutionPolicy)},
        "review policy preflight.gate_execution",
    )
    gate_execution = GateExecutionPolicy(**raw_gate)
    validate_gate_execution_policy(gate_execution)
    gate_field = "review policy preflight.full_suite_gate_commands"
    gate_commands = str_tuple(raw_pre["full_suite_gate_commands"], gate_field)
    preflight = ReviewPreflightPolicy(
        gate_execution=gate_execution,
        hotspot_advisory=HotspotAdvisoryPolicy(**{
            key: _positive_int(value, f"preflight.hotspot_advisory.{key}")
            for key, value in raw_hotspot.items()
        }),
        protect_violation=raw_pre["protect_violation"],
        conflict_markers=raw_pre["conflict_markers"],
        whitespace_issues=raw_pre["whitespace_issues"],
        full_suite_gate_commands=tuple(non_empty_str(_normalize_gate(cmd), gate_field) for cmd in gate_commands),
        forbid_redundant_tests_when_full_suite=raw_pre["forbid_redundant_tests_when_full_suite"],
    )

    raw_modes = check_keys(root["modes"], set(_REQUIRED_MODES), "review policy modes")
    modes: dict[str, ReviewModeSpec] = {}
    for name in REVIEW_MODES:
        entry = check_keys(
            raw_modes[name],
            {"llm_required", "diff_scope", "objective_binding"},
            f"review policy modes.{name}",
            optional={"auto_multi_agent_min_files", "auto_multi_agent_min_children"},
        )
        if not isinstance(entry["llm_required"], bool):
            raise ValueError(f"Invalid review policy modes.{name}.llm_required")
        min_files = (
            _positive_int(entry["auto_multi_agent_min_files"], f"modes.{name}.auto_multi_agent_min_files")
            if "auto_multi_agent_min_files" in entry
            else None
        )
        min_children = (
            _positive_int(entry["auto_multi_agent_min_children"], f"modes.{name}.auto_multi_agent_min_children")
            if "auto_multi_agent_min_children" in entry
            else None
        )
        modes[name] = ReviewModeSpec(
            name=name,  # type: ignore[arg-type]
            llm_required=entry["llm_required"],
            diff_scope=non_empty_str(entry["diff_scope"], f"review policy modes.{name}.diff_scope"),
            objective_binding=non_empty_str(entry["objective_binding"], f"review policy modes.{name}.objective_binding"),
            auto_multi_agent_min_files=min_files,
            auto_multi_agent_min_children=min_children,
        )

    raw_schema = check_keys(
        root["report_schema"], {"required_fields", "blocking_severities"}, "review policy report_schema",
    )
    report_schema = ReviewReportSchemaSpec(
        required_fields=str_tuple(raw_schema["required_fields"], "review policy report_schema.required_fields"),
        blocking_severities=str_tuple(
            raw_schema["blocking_severities"], "review policy report_schema.blocking_severities",
        ),
    )
    return ReviewPolicy(
        schema_version=root["schema_version"],
        repair_budget=repair_budget,
        preflight=preflight,
        modes=MappingProxyType(modes),
        report_schema=report_schema,
    )


_POLICY = load_review_policy()


def get_review_policy() -> ReviewPolicy:
    return _POLICY


def get_gate_execution_policy() -> GateExecutionPolicy:
    return get_review_policy().preflight.gate_execution


def is_full_suite_gate(command: str, policy: ReviewPolicy | None = None) -> bool:
    """Return True only when the normalized gate command matches a declared full-suite command."""
    active = _POLICY if policy is None else policy
    normalized = _normalize_gate(command or "")
    return bool(normalized) and normalized in active.preflight.full_suite_gate_commands
