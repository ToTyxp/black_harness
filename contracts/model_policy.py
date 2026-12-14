"""Validated turn defaults. JSON null explicitly delegates a setting to Codex."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, cast

MODEL_POLICY_PATH = Path(__file__).resolve().parents[1] / "model-policy.json"
_ROLES = {"worker", "review", "exec", "plan_audit", "deputy"}


@dataclass(frozen=True)
class RoleTurnPolicy:
    model: str | None
    effort: str | None
    allowed_efforts: tuple[str, ...]
    service_tier_preference: tuple[str, ...]


@dataclass(frozen=True)
class ModelPolicy:
    reasoning_efforts: tuple[str, ...]
    service_tiers: tuple[str, ...]
    roles: Mapping[str, RoleTurnPolicy]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate model policy key: {key}")
        result[key] = value
    return result


def _check_keys(value, keys, field):
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError(f"Invalid model policy {field}: expected {sorted(keys)}")


def _model(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
        raise ValueError(f"Invalid model: {value!r}")
    return value


def load_model_policy(path: Path = MODEL_POLICY_PATH) -> ModelPolicy:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    _check_keys(data, {"schema_version", "reasoning_efforts", "worker_max_effort",
                       "service_tiers", "service_tier_preference", "roles"}, "root")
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
    if data["service_tiers"] != ["ultrafast", "fast", "default", "flex"]:
        raise ValueError("Invalid service_tiers")
    tiers = tuple(data["service_tiers"])
    preference = data["service_tier_preference"]
    if (not isinstance(preference, list) or not preference or any(t not in tiers for t in preference)
            or len(set(preference)) != len(preference)):
        raise ValueError("Invalid service_tier_preference")

    _check_keys(data["roles"], _ROLES, "roles")
    roles = {}
    for role, defaults in data["roles"].items():
        _check_keys(defaults, {"model", "effort"}, role)
        allowed = worker_efforts if role == "worker" else efforts
        effort = defaults["effort"]
        if (effort is not None or role in ("worker", "review")) and effort not in allowed:
            raise ValueError(f"Invalid {role} effort: {effort!r}")
        model = _model(defaults["model"])
        if role in ("plan_audit", "deputy") and model is None:
            raise ValueError(f"Missing {role} model")
        roles[role] = RoleTurnPolicy(model, effort, allowed, tuple(preference))
    return ModelPolicy(efforts, tiers, MappingProxyType(roles))


_POLICY = load_model_policy()
VALID_REASONING_EFFORTS = _POLICY.reasoning_efforts
VALID_SERVICE_TIERS = _POLICY.service_tiers


def resolve_role_turn_policy(
    role: str, *, model: str | None = None, effort: str | None = None,
    spec_effort: str | None = None, service_tier: str | None = None,
) -> RoleTurnPolicy:
    """Resolve explicit overrides before worker slice settings and role defaults."""
    if not isinstance(role, str) or role not in _POLICY.roles:
        raise ValueError(f"Unknown model policy role: {role!r}")
    defaults = _POLICY.roles[role]
    if spec_effort is not None and role != "worker":
        raise ValueError("Only worker accepts spec_effort")
    selected = effort if effort is not None else spec_effort
    if selected is not None:
        if not isinstance(selected, str) or selected.strip().lower() not in defaults.allowed_efforts:
            raise ValueError(f"Invalid {role} reasoning effort: {selected!r}")
        selected = selected.strip().lower()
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
