"""Strict JSON decoder rejecting duplicate keys and non-finite numbers."""

from __future__ import annotations

import json
from math import isfinite
from typing import Any

from vocab import BbxError


def load_json_strict(text: str, *, phase: str = "cli") -> Any:
    """Decode JSON text while rejecting duplicate object keys and NaN/Infinity constants."""
    if not isinstance(text, str):
        raise BbxError(phase, "INVALID_JSON", "Expected JSON text", exit_code=2)

    def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise BbxError(phase, "DUPLICATE_KEY", f"Duplicate JSON key: {key}", exit_code=2)
            obj[key] = value
        return obj

    def _invalid_constant(raw: str) -> Any:
        raise BbxError(phase, "INVALID_JSON", f"Non-finite JSON constant: {raw}", exit_code=2)

    def _finite_float(raw: str) -> float:
        number = float(raw)
        if not isfinite(number):
            raise BbxError(phase, "INVALID_JSON", f"Non-finite JSON number: {raw}", exit_code=2)
        return number

    try:
        return json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_invalid_constant,
            parse_float=_finite_float,
        )
    except BbxError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise BbxError(phase, "INVALID_JSON", str(exc), exit_code=2) from exc
