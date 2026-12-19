"""Decode and select Codex service tiers."""

from collections.abc import Iterable, Mapping

from contracts.policies.model_policy import DEFAULT_SERVICE_TIER_PREFERENCE, VALID_SERVICE_TIERS


PREFERRED_TIER = DEFAULT_SERVICE_TIER_PREFERENCE[0]
_TIER_FAILURE_HINTS = (
    "unsupported", "invalid", "unavailable", "not available", "not supported", "unknown",
    "denied", "disallowed", "disabled", "not enabled", "not allowed", "does not support",
)


def normalize_service_tier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    cleaned = {"priority": "fast", "standard": "default"}.get(cleaned, cleaned)
    return cleaned if cleaned in VALID_SERVICE_TIERS else "unknown"


def supports_tier(supported: Iterable[str], tier: str) -> bool:
    return any(normalize_service_tier(value) == tier for value in supported)


def resolve_service_tier_candidates(
    explicit_tier: str | None,
    model: str | None,
    model_tiers: Mapping[str, frozenset[str]],
    unsupported_tiers: Mapping[str, set[str]],
    preference: tuple[str, ...] = DEFAULT_SERVICE_TIER_PREFERENCE,
) -> tuple[str, ...]:
    """Keep explicit overrides pinned and filter automatic candidates in policy order."""
    if explicit_tier is not None:
        return (explicit_tier,)
    supported = model_tiers.get(model) if model else None
    blocked = unsupported_tiers.get(model or "", set())
    return tuple(
        tier for tier in preference
        if tier not in blocked and (not supported or supports_tier(supported, tier))
    )


def should_fallback_service_tier(detail: str, current_tier: str | None, remaining_tiers: tuple[str, ...]) -> bool:
    """Return whether a rejected tier should deterministically fall back to the next tier."""
    if not current_tier or not remaining_tiers:
        return False
    lowered = detail.lower()
    if any(token in lowered for token in ("service_tier", "servicetier", "service tier")):
        return True
    names_tier = "tier" in lowered or (current_tier != "default" and current_tier in lowered.split())
    return names_tier and any(hint in lowered for hint in _TIER_FAILURE_HINTS)


def was_service_tier_silently_dropped(
    response: Mapping[str, object],
    requested_tier: str | None,
    remaining_tiers: tuple[str, ...],
) -> bool:
    """Return whether thread/start or thread/resume silently dropped a requested tier to standard/null."""
    if requested_tier in (None, "default") or not remaining_tiers or "serviceTier" not in response:
        return False
    return normalize_service_tier(response.get("serviceTier")) in (None, "default")


def model_tiers(entry: dict, *, cached: bool = False) -> frozenset[str]:
    speed_keys = ("additionalSpeedTiers",)
    tier_keys = ("serviceTiers",)
    default_keys = ("defaultServiceTier",)
    if cached:
        speed_keys += ("additional_speed_tiers",)
        tier_keys += ("service_tiers",)
        default_keys += ("default_service_tier",)

    values = [entry.get(key) for key in default_keys]
    for key in speed_keys:
        if isinstance(raw := entry.get(key), list):
            values.extend(raw)
    for key in tier_keys:
        if isinstance(raw := entry.get(key), list):
            values.extend(item.get("id") for item in raw if isinstance(item, dict))
    return frozenset(value.strip().lower() for value in values if isinstance(value, str) and value.strip())
