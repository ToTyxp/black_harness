"""Strict UTF-8 JSON codecs and bounded-memory receipt scanning."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import ExitStack
import json
from math import isfinite
from mmap import mmap
import re
from struct import Struct
from tempfile import SpooledTemporaryFile, TemporaryFile
from typing import Any, BinaryIO, TextIO

from vocab import BbxError


class StrictJsonError(ValueError):
    """Invalid JSON syntax, encoding or numeric value."""


class _DuplicateKey(StrictJsonError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _finite(raw: str) -> float:
    value = float(raw)
    if not isfinite(value):
        raise StrictJsonError(f"Non-finite JSON number: {raw}")
    return value


def loads_strict(raw: str | bytes | bytearray) -> Any:
    """Decode one UTF-8 document without implicit UTF-16/32 or BOM detection."""
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        elif isinstance(raw, str):
            raw.encode("utf-8")
        else:
            raise StrictJsonError("Expected JSON text or bytes")
        return json.loads(raw, object_pairs_hook=_unique_object, parse_float=_finite, parse_constant=_finite)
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


def dumps_strict(obj: Any, *, ensure_ascii: bool = True, sort_keys: bool = False,
                 indent: int | str | None = None, separators: tuple[str, str] | None = None) -> str:
    try:
        return json.dumps(obj, allow_nan=False, ensure_ascii=ensure_ascii, sort_keys=sort_keys,
                          indent=indent, separators=separators)
    except (TypeError, ValueError, RecursionError) as exc:
        raise StrictJsonError(str(exc)) from exc


def dumps_bytes_strict(obj: Any, *, ensure_ascii: bool = True, sort_keys: bool = False,
                       indent: int | str | None = None, separators: tuple[str, str] | None = None) -> bytes:
    try:
        return dumps_strict(obj, ensure_ascii=ensure_ascii, sort_keys=sort_keys,
                            indent=indent, separators=separators).encode("utf-8")
    except UnicodeError as exc:
        raise StrictJsonError(str(exc)) from exc


_SPACE = re.compile(rb"[ \t\r\n]*")
_LITERAL = re.compile(rb"true|false|null")
_NUMBER = re.compile(rb"-?(0|[1-9][0-9]*)(?:\.([0-9]+))?(?:[eE]([+-]?)0*([0-9]+))?")
_NONZERO = re.compile(rb"[1-9]")
# Each unit decodes to one character. Keep UTF-8 sequences and escaped surrogate
# pairs together so equivalent keys have identical chunk boundaries.
_STRING_CHUNK = re.compile(
    rb'(?:[\x20-\x21\x23-\x5b\x5d-\x7f]|[\xc2-\xf4][\x80-\xbf]{1,3}'
    rb'|\\(?:["\\/bfnrt]|u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4})){1,1024}'
)
_WORD = Struct("q")
_RECORD = Struct("qqI")
_CACHE_LIMIT = 512
_OVERFLOW = str(2**1024 - 2**970).encode()


def _number_end(data: bytes | mmap, start: int) -> int:
    match = _NUMBER.match(data, start)
    if not match:
        raise StrictJsonError(f"Expected JSON value at byte {start}")
    if match.start(2) < 0 and match.start(4) < 0:
        return match.end()  # Integers have no floating-point range restriction.

    # Binary64 overflows at the integer 2**1024 - 2**970 (309 decimal
    # digits). No digits after that precision can change the overflow test.
    width = len(_OVERFLOW)
    left, right = match.span(1)
    first, last = match.span(2)
    if data[left] == ord("0"):
        significant = _NONZERO.search(data, first, last) if first >= 0 else None
        if significant is None:
            return match.end()
        shift = first - significant.start()
        first = significant.start()
        digits = b""
    else:
        shift = right - left
        digits = data[left:min(right, left + width)]
    if first >= 0:
        digits += data[first:min(last, first + width - len(digits))]
    if match.start(4) >= 0:
        # Larger exponents dominate even the longest addressable mantissa.
        exponent = int(data[match.start(4):min(match.end(4), match.start(4) + 20)])
        shift += -exponent if match[3] == b"-" else exponent
    if shift > width or (shift == width and digits.ljust(width, b"0") >= _OVERFLOW):
        raise StrictJsonError(f"Non-finite JSON number at byte {start}")
    return match.end()


class _KeyIndex:
    """Intern decoded key chunks by object and prefix, comparing exact contents.

    A bounded dict handles small receipts. Further entries use a temporary
    chained hash table sized from the input length. No key or digest alone
    can alias a different key, even on a hash collision.
    """

    def __init__(self, resources: ExitStack, size: int):
        self.resources = resources
        self.cache: dict[tuple[int, str], int] = {}
        # Disk offsets double as IDs, disjoint from the in-memory IDs.
        self.buckets = max(_CACHE_LIMIT // _WORD.size + 1, size // 16)
        self.file = None

    def intern(self, parent: int, chunk: str) -> tuple[int, bool]:
        key = parent, chunk
        if key in self.cache:
            return self.cache[key], False
        if len(self.cache) < _CACHE_LIMIT:
            identifier = len(self.cache) + 1
            self.cache[key] = identifier
            return identifier, True

        if self.file is None:
            self.file = self.resources.enter_context(TemporaryFile())
            self.file.truncate(self.buckets * _WORD.size)
        stream = self.file
        bucket = hash(key) % self.buckets * _WORD.size
        stream.seek(bucket)
        head, = _WORD.unpack(stream.read(_WORD.size))
        payload = chunk.encode("utf-8", "surrogatepass")
        offset = head
        while offset:
            stream.seek(offset)
            link, prefix, length = _RECORD.unpack(stream.read(_RECORD.size))
            if prefix == parent and length == len(payload) and stream.read(length) == payload:
                return offset, False
            offset = link
        offset = stream.seek(0, 2)
        stream.write(_RECORD.pack(head, parent, len(payload)))
        stream.write(payload)
        stream.seek(bucket)
        stream.write(_WORD.pack(offset))
        return offset, True


class _Scanner:
    def __init__(self, data: bytes | mmap):
        self.data = data
        self.pos = 0

    def space(self) -> None:
        self.pos = _SPACE.match(self.data, self.pos).end()

    def take(self, token: str) -> bool:
        if self.pos < len(self.data) and self.data[self.pos] == ord(token):
            self.pos += 1
            return True
        return False

    def expect(self, token: str) -> None:
        if not self.take(token):
            raise StrictJsonError(f"Expected {token!r} at byte {self.pos}")

    def string(self) -> Iterator[str]:
        self.expect('"')
        while match := _STRING_CHUNK.match(self.data, self.pos):
            try:
                yield json.loads('"' + match[0].decode("utf-8") + '"')
            except ValueError as exc:
                raise StrictJsonError(f"Invalid JSON string at byte {self.pos}") from exc
            self.pos = match.end()
        self.expect('"')

    def key(self, index: _KeyIndex, parent: int, limit: int | None) -> str | None:
        start = self.pos
        parts = []
        length = 0
        for chunk in self.string():
            parent, _ = index.intern(parent, chunk)
            length += len(chunk)
            if limit is None or length <= limit:
                parts.append(chunk)
        # Empty chunks mark the end, distinguishing a key from its prefixes.
        _, fresh = index.intern(parent, "")
        if not fresh:
            raise _DuplicateKey(f"Duplicate JSON key at byte {start}")
        return "".join(parts) if limit is None or length <= limit else None

    def scan(self, fields: Collection[str] | None, *, object_only: bool) -> dict[str, tuple[int, int]]:
        self.space()
        root = self.pos
        if object_only and self.data[root:root + 1] != b"{":
            raise StrictJsonError("Expected a JSON object")
        limit = None if fields is None else max(map(len, fields), default=0)
        ranges = {}
        with ExitStack() as resources:
            index = _KeyIndex(resources, len(self.data))
            stack = resources.enter_context(SpooledTemporaryFile(max_size=8192))
            # Zero denotes the document, negative offsets identify objects,
            # positive offsets identify arrays. The stack spills for deep input.
            parent = 0
            while True:
                if parent < 0:
                    top = parent == -root - 1
                    key = self.key(index, parent, limit if top else 0)
                    self.space()
                    self.expect(":")
                    self.space()
                    if top:
                        field, start = key, self.pos

                opening = self.pos
                if self.take("{") or self.take("["):
                    obj = self.data[opening] == ord("{")
                    self.space()
                    if not self.take("}" if obj else "]"):
                        stack.write(_WORD.pack(parent))
                        parent = -(opening + 1) if obj else opening + 1
                        continue
                elif self.data[self.pos:self.pos + 1] == b'"':
                    for _ in self.string():
                        pass
                elif match := _LITERAL.match(self.data, self.pos):
                    self.pos = match.end()
                else:
                    self.pos = _number_end(self.data, self.pos)

                while parent:
                    if parent == -root - 1 and field is not None and (fields is None or field in fields):
                        ranges[field] = start, self.pos
                    self.space()
                    if self.take(","):
                        self.space()
                        break
                    self.expect("}" if parent < 0 else "]")
                    stack.seek(-_WORD.size, 1)
                    parent, = _WORD.unpack(stack.read(_WORD.size))
                    stack.seek(-_WORD.size, 1)
                else:
                    self.space()
                    if self.pos != len(self.data):
                        raise StrictJsonError(f"Trailing JSON data at byte {self.pos}")
                    return ranges


def scan_json_strict(data: bytes | mmap) -> None:
    """Validate a complete UTF-8 JSON document without materializing its values."""
    _Scanner(data).scan((), object_only=False)


def scan_object_fields(data: bytes | mmap, fields: Collection[str] | None = None) -> dict[str, tuple[int, int]]:
    """Validate one object and return selected half-open byte ranges, excluding whitespace.

    Omit fields to return all names. Working memory is bounded independently
    of the document apart from the requested names and returned ranges.
    """
    return _Scanner(data).scan(None if fields is None else frozenset(fields), object_only=True)
