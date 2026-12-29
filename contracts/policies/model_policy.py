"""Validated turn defaults. JSON null explicitly delegates a setting to Codex."""

from __future__ import annotations

import sys
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, cast

from contracts.primitives.json_strict import loads_strict
from contracts.primitives.schema import check_keys, non_empty_str, str_tuple

MODEL_POLICY_PATH = Path(__file__).resolve().parents[2] / "model-policy.json"
_ROLES = {"worker", "review", "exec", "plan_audit"}


@dataclass(frozen=True)
class RoleTurnPolicy:
    model: str | None
    effort: str | None
    allowed_efforts: tuple[str, ...]
    service_tier_preference: tuple[str, ...]


@dataclass(frozen=True)
class PoolConcurrencyPolicy:
    max_threads: int
    max_depth: int
    max_active_turns: int
    max_active_worker_turns: int
    soft_max_rss_mb: int


@dataclass(frozen=True)
class WorkerContextPolicy:
    max_inline_bytes: int
    max_initial_bytes: int
    max_reads_per_round: int
    max_read_bytes_per_round: int
    max_total_read_bytes: int
    max_context_rounds: int


@dataclass(frozen=True)
class EffortTurnTimeout:
    soft_sec: float
    max_sec: float


@dataclass(frozen=True)
class ModelPolicy:
    reasoning_efforts: tuple[str, ...]
    service_tiers: tuple[str, ...]
    timeouts: Mapping[str, float]
    effort_turn_timeouts: Mapping[str, EffortTurnTimeout]
    pool: PoolConcurrencyPolicy
    max_parallel_verifies: int
    worker_context: WorkerContextPolicy
    roles: Mapping[str, RoleTurnPolicy]

    @property
    def max_turn_sec(self) -> float:
        return max(timeout.max_sec for timeout in self.effort_turn_timeouts.values())

    @property
    def max_worker_turn_sec(self) -> float:
        return max(self.effort_turn_timeouts[key].max_sec for key in self.roles["worker"].allowed_efforts)


def _positive_limits(raw: object, kind: type[PoolConcurrencyPolicy] | type[WorkerContextPolicy],
                     name: str) -> dict[str, int]:
    values = check_keys(raw, {f.name for f in fields(kind)}, f"model policy {name}")
    for key, value in values.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid {name}.{key}: expected positive integer")
    return values


def _seconds(value: object, field: str) -> float:
    if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
        raise ValueError(f"Invalid {field}: {value!r}")
    return float(value)


def _effort_timeouts(raw: object, efforts: tuple[str, ...]) -> Mapping[str, EffortTurnTimeout]:
    table = check_keys(raw, set(efforts), "effort_turn_timeouts")
    result = {}
    previous = None
    for effort in efforts:
        field = f"effort_turn_timeouts.{effort}"
        row = check_keys(table[effort], {"soft_sec", "max_sec"}, field)
        timeout = EffortTurnTimeout(**{key: _seconds(value, f"{field}.{key}") for key, value in row.items()})
        if timeout.soft_sec > timeout.max_sec:
            raise ValueError(f"Expected {field}.soft_sec <= max_sec")
        if previous and (timeout.soft_sec < previous.soft_sec or timeout.max_sec < previous.max_sec):
            raise ValueError(f"Decreasing {field}")
        result[effort] = previous = timeout
    return MappingProxyType(result)


def _model(value: str | None) -> str | None:
    return None if value is None else non_empty_str(value, "model")


def load_model_policy(path: Path = MODEL_POLICY_PATH) -> ModelPolicy:
    data = loads_strict(path.read_bytes())
    check_keys(data, {"schema_version", "reasoning_efforts", "worker_max_effort",
                      "timeouts", "effort_turn_timeouts", "pool", "max_parallel_verifies", "service_tiers",
                      "service_tier_preference", "roles", "worker_context"}, "model policy root")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("Unsupported model policy schema_version")
    # The wire vocabulary and escalation order are fixed by the protocol.
    if data["reasoning_efforts"] != ["low", "medium", "high", "xhigh", "max"]:
        raise ValueError("Invalid reasoning_efforts")
    efforts = tuple(data["reasoning_efforts"])
    cap = data["worker_max_effort"]
    if cap not in efforts:
        raise ValueError("Invalid worker_max_effort")
    worker_efforts = efforts[:efforts.index(cap) + 1]

    timeout_keys = {"turn_sec", "model_catalog_sec", "detach_sec", "stalled_detach_sec",
                    "idle_sec", "overtime_idle_sec", "lead_wall_timeout_sec"}
    check_keys(data["timeouts"], timeout_keys, "model policy timeouts")
    timeouts = {key: _seconds(value, f"timeouts.{key}") for key, value in data["timeouts"].items()}
    if not timeouts["overtime_idle_sec"] <= timeouts["idle_sec"] <= timeouts["turn_sec"]:
        raise ValueError("Expected timeouts.overtime_idle_sec <= idle_sec <= turn_sec")
    effort_timeouts = _effort_timeouts(data["effort_turn_timeouts"], efforts)
    if timeouts["detach_sec"] > timeouts["stalled_detach_sec"]:
        raise ValueError("Expected timeouts.detach_sec <= timeouts.stalled_detach_sec")

    pool = PoolConcurrencyPolicy(**_positive_limits(data["pool"], PoolConcurrencyPolicy, "pool"))
    if pool.max_active_worker_turns > pool.max_active_turns:
        raise ValueError("pool.max_active_worker_turns exceeds pool.max_active_turns")
    max_parallel_verifies = data["max_parallel_verifies"]
    if type(max_parallel_verifies) is not int or not 1 <= max_parallel_verifies <= pool.max_active_turns:
        raise ValueError("Expected integer 1 <= max_parallel_verifies <= pool.max_active_turns")

    context = WorkerContextPolicy(**_positive_limits(data["worker_context"], WorkerContextPolicy, "worker_context"))
    if context.max_inline_bytes > context.max_initial_bytes:
        raise ValueError("worker_context.max_inline_bytes exceeds max_initial_bytes")
    if context.max_read_bytes_per_round > context.max_total_read_bytes:
        raise ValueError("worker_context.max_read_bytes_per_round exceeds max_total_read_bytes")

    if data["service_tiers"] != ["ultrafast", "fast", "default", "flex"]:
        raise ValueError("Invalid service_tiers")
    tiers = tuple(data["service_tiers"])
    preference = str_tuple(data["service_tier_preference"], "service_tier_preference")
    if any(t not in tiers for t in preference):
        raise ValueError("Invalid service_tier_preference")

    check_keys(data["roles"], _ROLES, "model policy roles")
    roles = {}
    for role, defaults in data["roles"].items():
        check_keys(defaults, {"model", "effort"}, f"model policy {role}")
        allowed = worker_efforts if role == "worker" else efforts
        effort = defaults["effort"]
        if (effort is not None or role != "exec") and effort not in allowed:
            raise ValueError(f"Invalid {role} effort: {effort!r}")
        model = _model(defaults["model"])
        if role == "plan_audit" and model is None:
            raise ValueError(f"Missing {role} model")
        roles[role] = RoleTurnPolicy(model, effort, allowed, preference)
    return ModelPolicy(efforts, tiers, MappingProxyType(timeouts), effort_timeouts, pool,
                       max_parallel_verifies, context, MappingProxyType(roles))


_POLICY = load_model_policy()
VALID_REASONING_EFFORTS = _POLICY.reasoning_efforts
VALID_SERVICE_TIERS = _POLICY.service_tiers
DEFAULT_TURN_TIMEOUT_SEC = _POLICY.timeouts["turn_sec"]
IDLE_TIMEOUT_SEC = _POLICY.timeouts["idle_sec"]
OVERTIME_IDLE_TIMEOUT_SEC = _POLICY.timeouts["overtime_idle_sec"]
LEAD_WALL_TIMEOUT_SEC = _POLICY.timeouts["lead_wall_timeout_sec"]
MAX_TURN_TIMEOUT_SEC = _POLICY.max_turn_sec
MAX_WORKER_TURN_SEC = _POLICY.max_worker_turn_sec
MAX_PARALLEL_VERIFIES = _POLICY.max_parallel_verifies
DETACH_TIMEOUT_SEC = _POLICY.timeouts["detach_sec"]
STALLED_DETACH_TIMEOUT_SEC = _POLICY.timeouts["stalled_detach_sec"]
MODEL_CATALOG_TIMEOUT_SEC = _POLICY.timeouts["model_catalog_sec"]


def get_worker_context_policy() -> WorkerContextPolicy:
    return _POLICY.worker_context


def get_pool_policy() -> PoolConcurrencyPolicy:
    return _POLICY.pool


def get_max_parallel_verifies() -> int:
    return _POLICY.max_parallel_verifies


def get_role_policy(role: str) -> RoleTurnPolicy:
    if not isinstance(role, str) or role not in _POLICY.roles:
        raise ValueError(f"Unknown model policy role: {role!r}")
    return _POLICY.roles[role]


def validate_role_effort(role: str, raw: str | None) -> str | None:
    allowed = get_role_policy(role).allowed_efforts
    if raw is None:
        return None
    if not isinstance(raw, str) or raw.strip().lower() not in allowed:
        raise ValueError(f"Invalid {role} reasoning effort: {raw!r}")
    return raw.strip().lower()


def escalate_role_effort(
    role: str, effective_effort: str | None, *, max_effort: str | None = None,
) -> str:
    policy = resolve_role_turn_policy(role, effort=effective_effort)
    levels = policy.allowed_efforts
    if policy.effort is None:
        raise ValueError(f"Missing {role} reasoning effort")
    cap = validate_role_effort(role, max_effort) or levels[-1]
    current, ceiling = levels.index(policy.effort), levels.index(cap)
    if current > ceiling:
        raise ValueError(f"{role} effort exceeds max_effort: {cap!r}")
    return levels[min(current + 1, ceiling)]


def resolve_role_turn_policy(
    role: str, *, model: str | None = None, effort: str | None = None,
    spec_effort: str | None = None, service_tier: str | None = None,
) -> RoleTurnPolicy:
    """Resolve explicit overrides before worker slice settings and role defaults."""
    defaults = get_role_policy(role)
    if spec_effort is not None and role != "worker":
        raise ValueError("Only worker accepts spec_effort")
    selected = validate_role_effort(role, effort if effort is not None else spec_effort)
    preference = defaults.service_tier_preference
    if service_tier is not None:
        if not isinstance(service_tier, str) or service_tier.strip().lower() not in VALID_SERVICE_TIERS:
            raise ValueError(f"Invalid service tier: {service_tier!r}")
        preference = (service_tier.strip().lower(),)
    return replace(
        defaults, model=defaults.model if model is None else _model(model),
        effort=defaults.effort if selected is None else selected, service_tier_preference=preference,
    )


def resolve_turn_timeouts(role: str, effort: str | None = None) -> EffortTurnTimeout:
    selected = resolve_role_turn_policy(role, effort=effort).effort
    # Only exec may delegate effort selection to Codex.
    return _POLICY.effort_turn_timeouts["high" if selected is None else selected]


_WORKER = resolve_role_turn_policy("worker")
WORKER_REASONING_EFFORTS = _WORKER.allowed_efforts
DEFAULT_WORKER_EFFORT = cast(str, _WORKER.effort)
AUTO_ESCALATE_MAX_EFFORT = WORKER_REASONING_EFFORTS[-1]
DEFAULT_SERVICE_TIER_PREFERENCE = _WORKER.service_tier_preference
