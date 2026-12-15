"""Validated top-level review policy schema and single-source ReviewPort contract."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping, Optional, Protocol, Tuple

from .json_strict import load_json_strict

REVIEW_POLICY_PATH = Path(__file__).resolve().parents[1] / "review-policy.json"
ReviewMode = Literal["gate_only_skip", "subbranch", "incremental", "trunk_seam", "trunk_final"]
REVIEW_MODES: Tuple[str, ...] = ("gate_only_skip", "subbranch", "incremental", "trunk_seam", "trunk_final")
PreflightAction = Literal["block", "warn"]
_PREFLIGHT_ACTIONS = frozenset({"block", "warn"})
_REQUIRED_MODES = frozenset(REVIEW_MODES)


@dataclass(frozen=True)
class ReviewPreflightPolicy:
    protect_violation: PreflightAction
    conflict_markers: PreflightAction
    whitespace_issues: PreflightAction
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
class ReviewPolicy:
    schema_version: int
    preflight: ReviewPreflightPolicy
    modes: Mapping[str, ReviewModeSpec]
    report_schema: ReviewReportSchemaSpec


@dataclass(frozen=True)
class ReviewRequest:
    repo: Path
    branch: str
    gate: Optional[str] = None
    plan: Optional[str] = None
    prior_review: Optional[str] = None
    focus: Optional[str] = None
    protect: Tuple[str, ...] = ()
    out: Optional[Path] = None
    agy_session: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    multi_agent: Optional[bool] = None


class ReviewPort(Protocol):
    """Sole orchestration boundary for branch review preflight, mode routing, and archival."""

    def run_review(self, request: ReviewRequest) -> Tuple[dict[str, Any], int]: ...


def _check_keys(value: Any, expected: set[str], field: str, *, optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid review policy {field}: expected JSON object")
    allowed = expected | (optional or set())
    keys = set(value.keys())
    if not expected.issubset(keys) or not keys.issubset(allowed):
        raise ValueError(f"Invalid review policy {field}: expected {sorted(expected)}, optional {sorted(optional or ())}")
    return value


def _non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"Invalid review policy {field}: expected trimmed non-empty string")
    return value


def _positive_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"Invalid review policy {field}: expected positive integer")
    return value


def _str_tuple(value: Any, field: str) -> Tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"Invalid review policy {field}: expected non-empty list")
    items = tuple(_non_empty_str(item, f"{field}[]") for item in value)
    if len(set(items)) != len(items):
        raise ValueError(f"Invalid review policy {field}: duplicate entries")
    return items


def load_review_policy(path: Path = REVIEW_POLICY_PATH) -> ReviewPolicy:
    try:
        data = load_json_strict(path.read_text(encoding="utf-8"), phase="review_policy")
    except Exception as exc:
        raise ValueError(f"Failed to load review policy {path}: {exc}") from exc

    root = _check_keys(data, {"schema_version", "preflight", "modes", "report_schema"}, "root")
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("Unsupported review policy schema_version")

    raw_pre = _check_keys(
        root["preflight"],
        {
            "protect_violation",
            "conflict_markers",
            "whitespace_issues",
            "full_suite_gate_commands",
            "forbid_redundant_tests_when_full_suite",
        },
        "preflight",
    )
    for key in ("protect_violation", "conflict_markers", "whitespace_issues"):
        if raw_pre[key] not in _PREFLIGHT_ACTIONS:
            raise ValueError(f"Invalid review policy preflight.{key}: {raw_pre[key]!r}")
    if not isinstance(raw_pre["forbid_redundant_tests_when_full_suite"], bool):
        raise ValueError("Invalid review policy preflight.forbid_redundant_tests_when_full_suite")
    preflight = ReviewPreflightPolicy(
        protect_violation=raw_pre["protect_violation"],
        conflict_markers=raw_pre["conflict_markers"],
        whitespace_issues=raw_pre["whitespace_issues"],
        full_suite_gate_commands=tuple(
            " ".join(cmd.split()) for cmd in _str_tuple(raw_pre["full_suite_gate_commands"], "preflight.full_suite_gate_commands")
        ),
        forbid_redundant_tests_when_full_suite=raw_pre["forbid_redundant_tests_when_full_suite"],
    )

    raw_modes = _check_keys(root["modes"], set(_REQUIRED_MODES), "modes")
    modes: dict[str, ReviewModeSpec] = {}
    for name in REVIEW_MODES:
        entry = _check_keys(
            raw_modes[name],
            {"llm_required", "diff_scope", "objective_binding"},
            f"modes.{name}",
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
            diff_scope=_non_empty_str(entry["diff_scope"], f"modes.{name}.diff_scope"),
            objective_binding=_non_empty_str(entry["objective_binding"], f"modes.{name}.objective_binding"),
            auto_multi_agent_min_files=min_files,
            auto_multi_agent_min_children=min_children,
        )

    raw_schema = _check_keys(root["report_schema"], {"required_fields", "blocking_severities"}, "report_schema")
    report_schema = ReviewReportSchemaSpec(
        required_fields=_str_tuple(raw_schema["required_fields"], "report_schema.required_fields"),
        blocking_severities=_str_tuple(raw_schema["blocking_severities"], "report_schema.blocking_severities"),
    )
    return ReviewPolicy(
        schema_version=root["schema_version"],
        preflight=preflight,
        modes=MappingProxyType(modes),
        report_schema=report_schema,
    )


_POLICY = load_review_policy()


def get_review_policy() -> ReviewPolicy:
    return _POLICY


def is_full_suite_gate(command: str, policy: ReviewPolicy | None = None) -> bool:
    """Return True only when the normalized gate command matches a declared full-suite command."""
    active = _POLICY if policy is None else policy
    normalized = " ".join((command or "").strip().split())
    return normalized in active.preflight.full_suite_gate_commands
