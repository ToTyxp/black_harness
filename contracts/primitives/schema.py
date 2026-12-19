"""Validation shared by JSON policy schemas."""

from typing import Any


def check_keys(value: Any, expected: set[str], field: str, *, optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {field}: expected JSON object")
    allowed = expected | (optional or set())
    if (not expected <= value.keys() <= allowed
            or any(not isinstance(key, str) or "\x00" in key for key in value)):
        raise ValueError(f"Invalid {field}: expected {sorted(expected)}, optional {sorted(optional or ())}")
    return value


def non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise ValueError(f"Invalid {field}: expected trimmed non-empty string")
    return value


def str_tuple(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"Invalid {field}: expected non-empty list")
    items = tuple(non_empty_str(item, f"{field}[]") for item in value)
    if len(set(items)) != len(items):
        raise ValueError(f"Invalid {field}: duplicate entries")
    return items
