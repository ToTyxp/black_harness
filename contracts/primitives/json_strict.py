"""Strict UTF-8 JSON codecs."""

from __future__ import annotations

import json
from math import isfinite
from typing import Any, BinaryIO, TextIO

from vocab import BbxError


class StrictJsonError(ValueError):
    """Invalid JSON syntax, encoding or numeric value."""


class _DuplicateKey(StrictJsonError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        key.encode("utf-8")
        if key in result:
            raise _DuplicateKey(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _finite(raw: str) -> float:
    value = float(raw)
    if not isfinite(value):
        raise StrictJsonError(f"Non-finite JSON number: {raw}")
    return value


def _check_decoded_strings(value: Any) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for child in value.values():
            _check_decoded_strings(child)
    elif isinstance(value, list):
        for child in value:
            _check_decoded_strings(child)


def loads_strict(raw: str | bytes | bytearray) -> Any:
    """Decode one UTF-8 document without implicit UTF-16/32 or BOM detection."""
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        elif isinstance(raw, str):
            raw.encode("utf-8")
        else:
            raise StrictJsonError("Expected JSON text or bytes")
        value = json.loads(raw, object_pairs_hook=_unique_object, parse_float=_finite, parse_constant=_finite)
        _check_decoded_strings(value)
        return value
    except StrictJsonError:
        raise
    except (ValueError, RecursionError) as exc:
        raise StrictJsonError(str(exc)) from exc


def load_strict(stream: TextIO | BinaryIO) -> Any:
    try:
        raw = stream.read()
    except UnicodeError as exc:
        raise StrictJsonError(str(exc)) from exc
    return loads_strict(raw)


def load_json_strict(raw: str | bytes | bytearray, *, phase: str = "cli") -> Any:
    """Translate wire errors into the CLI's stable phase, code and exit status."""
    try:
        return loads_strict(raw)
    except StrictJsonError as exc:
        code = "DUPLICATE_KEY" if isinstance(exc, _DuplicateKey) else "INVALID_JSON"
        raise BbxError(phase, code, str(exc), exit_code=2) from exc


def _check_encodable(value: Any) -> None:
    if isinstance(value, str):
        str.encode(value, "utf-8")
    elif isinstance(value, dict):
        names = set()
        for key, child in value.items():
            if not isinstance(key, str):
                raise StrictJsonError("JSON object keys must be strings")
            name = str.__str__(key)
            name.encode("utf-8")
            if name in names:
                raise _DuplicateKey(f"Duplicate JSON key: {name}")
            names.add(name)
            _check_encodable(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _check_encodable(child)


def dumps_strict(obj: Any, *, ensure_ascii: bool = True, sort_keys: bool = False,
                 indent: int | str | None = None, separators: tuple[str, str] | None = None) -> str:
    try:
        _check_encodable(obj)
        return json.dumps(obj, allow_nan=False, ensure_ascii=ensure_ascii, sort_keys=sort_keys,
                          indent=indent, separators=separators)
    except StrictJsonError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise StrictJsonError(str(exc)) from exc


def dumps_bytes_strict(obj: Any, *, ensure_ascii: bool = True, sort_keys: bool = False,
                       indent: int | str | None = None, separators: tuple[str, str] | None = None) -> bytes:
    try:
        return dumps_strict(obj, ensure_ascii=ensure_ascii, sort_keys=sort_keys,
                            indent=indent, separators=separators).encode("utf-8")
    except UnicodeError as exc:
        raise StrictJsonError(str(exc)) from exc
