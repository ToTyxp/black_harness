"""Decode and select Codex service tiers."""

from collections.abc import Mapping

from contracts.runner_contract import DEFAULT_SERVICE_TIER_PREFERENCE


PREFERRED_TIER = next(iter(DEFAULT_SERVICE_TIER_PREFERENCE), "")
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
    return {
        "priority": "fast",
        "fast": "fast",
        "ultrafast": "ultrafast",
        "flex": "flex",
        "default": "default",
        "standard": "default",
    }.get(cleaned, "unknown")


def resolve_service_tier_candidates(
    explicit_tier: str | None,
    model: str | None,
    model_tiers: Mapping[str, frozenset[str]],
    unsupported_tiers: Mapping[str, set[str]],
    preference: tuple[str, ...] = DEFAULT_SERVICE_TIER_PREFERENCE,
) -> tuple[str, ...]:
    """Resolve ordered serviceTier candidates, preferring ultrafast and degrading to fast."""
    if explicit_tier:
        return (explicit_tier,)
    candidates = list(preference)
    if model and (supported := model_tiers.get(model)):
        effective = set(supported)
        if "priority" in effective:
            effective.add("fast")
        candidates = [tier for tier in candidates if tier in effective]
        if not candidates:
            return ()
    blocked = unsupported_tiers.get(model or "", set())
    return tuple(tier for tier in candidates if tier not in blocked)


def should_fallback_service_tier(detail: str, current_tier: str | None, remaining_tiers: tuple[str, ...]) -> bool:
    """Return whether a failed ultrafast request should deterministically fall back to the next tier."""
    if current_tier != "ultrafast" or not remaining_tiers:
        return False
    lowered = detail.lower()
    if any(token in lowered for token in ("ultrafast", "service_tier", "servicetier", "service tier")):
        return True
    return "tier" in lowered and any(hint in lowered for hint in _TIER_FAILURE_HINTS)


def was_service_tier_silently_dropped(
    response: Mapping[str, object],
    requested_tier: str | None,
    remaining_tiers: tuple[str, ...],
) -> bool:
    """Return whether thread/start or thread/resume silently dropped ultrafast to standard/null."""
    if requested_tier != "ultrafast" or not remaining_tiers or "serviceTier" not in response:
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
