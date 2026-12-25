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
    max_active_write_turns: int


@dataclass(frozen=True)
class ModelPolicy:
    reasoning_efforts: tuple[str, ...]
    service_tiers: tuple[str, ...]
    timeouts: Mapping[str, float]
    pool: PoolConcurrencyPolicy
    roles: Mapping[str, RoleTurnPolicy]


def _model(value: str | None) -> str | None:
    return None if value is None else non_empty_str(value, "model")


def load_model_policy(path: Path = MODEL_POLICY_PATH) -> ModelPolicy:
    data = loads_strict(path.read_bytes())
    check_keys(data, {"schema_version", "reasoning_efforts", "worker_max_effort",
                      "timeouts", "pool", "service_tiers", "service_tier_preference", "roles"}, "model policy root")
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

    timeout_keys = {"turn_sec", "model_catalog_sec", "detach_sec", "stalled_detach_sec"}
    check_keys(data["timeouts"], timeout_keys, "model policy timeouts")
    timeouts = {}
    for key, value in data["timeouts"].items():
        if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
            raise ValueError(f"Invalid timeouts.{key}: {value!r}")
        timeouts[key] = float(value)
    if timeouts["detach_sec"] > timeouts["stalled_detach_sec"]:
        raise ValueError("Expected timeouts.detach_sec <= timeouts.stalled_detach_sec")

    raw_pool = check_keys(data["pool"], {f.name for f in fields(PoolConcurrencyPolicy)}, "model policy pool")
    for key, value in raw_pool.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid pool.{key}: expected positive integer")
    pool = PoolConcurrencyPolicy(**raw_pool)
    if pool.max_active_write_turns > pool.max_active_turns:
        raise ValueError("pool.max_active_write_turns exceeds pool.max_active_turns")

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
    return ModelPolicy(efforts, tiers, MappingProxyType(timeouts), pool, MappingProxyType(roles))


_POLICY = load_model_policy()
VALID_REASONING_EFFORTS = _POLICY.reasoning_efforts
VALID_SERVICE_TIERS = _POLICY.service_tiers
DEFAULT_TURN_TIMEOUT_SEC = _POLICY.timeouts["turn_sec"]
DETACH_TIMEOUT_SEC = _POLICY.timeouts["detach_sec"]
STALLED_DETACH_TIMEOUT_SEC = _POLICY.timeouts["stalled_detach_sec"]
MODEL_CATALOG_TIMEOUT_SEC = _POLICY.timeouts["model_catalog_sec"]


def get_pool_policy() -> PoolConcurrencyPolicy:
    return _POLICY.pool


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


_WORKER = resolve_role_turn_policy("worker")
WORKER_REASONING_EFFORTS = _WORKER.allowed_efforts
DEFAULT_WORKER_EFFORT = cast(str, _WORKER.effort)
AUTO_ESCALATE_MAX_EFFORT = WORKER_REASONING_EFFORTS[-1]
DEFAULT_SERVICE_TIER_PREFERENCE = _WORKER.service_tier_preference
