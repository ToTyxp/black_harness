"""Pure file edits and one-based, inclusive context requests against a frozen tree."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from io import StringIO
import re

from .path_rules import fold, is_metadata_path, repo_path

VALID_BATCH_EDIT_OPS = ("create", "replace", "edit", "delete", "rename")


def _path(raw: str) -> str:
    path = repo_path(raw)
    if not path.strip() or is_metadata_path(path):
        raise ValueError(f"Invalid file path: {path!r}")
    path.encode("utf-8")
    return path


@dataclass(frozen=True)
class BatchEdit:
    op: str
    path: str
    old: str | None = None
    new: str | None = None
    from_path: str | None = None
    start_line: int | None = None
    end_line: int | None = None

    def __post_init__(self) -> None:
        if self.op not in VALID_BATCH_EDIT_OPS:
            raise ValueError("Invalid batch edit operation")
        if self.start_line is not None or self.end_line is not None:
            if self.op != "edit" or self.old is not None:
                raise ValueError("Only edit without old accepts a line range")
            _check_range(self.path, self.start_line, self.end_line)
        else:
            _path(self.path)
            if self.op == "edit":
                if not isinstance(self.old, str) or not self.old or self.old == self.new:
                    raise ValueError("edit requires a nonempty old anchor and a distinct replacement")
            elif self.old is not None:
                raise ValueError("Only edit accepts old")
        if self.op in ("create", "replace", "edit"):
            if not isinstance(self.new, str):
                raise ValueError(f"{self.op} requires new text")
        elif self.new is not None:
            raise ValueError(f"{self.op} does not accept new")
        for text in (self.old, self.new):
            if text is not None:
                if "\0" in text:
                    raise ValueError("Batch edits require text without NUL")
                text.encode("utf-8")
        if self.op == "rename":
            if self.from_path is None or fold(_path(self.from_path)) == fold(self.path):
                raise ValueError("rename requires a distinct from_path")
        elif self.from_path is not None:
            raise ValueError("Only rename accepts from_path")


def batch_edit_item_schema(*, require_all: bool) -> dict:
    """Codex requires explicit nulls for unused fields. Inline edits may omit them."""
    return {
        "type": "object", "additionalProperties": False,
        "required": [f.name for f in fields(BatchEdit)] if require_all else ["op", "path"],
        "properties": {
            "op": {"type": "string", "enum": list(VALID_BATCH_EDIT_OPS)},
            "path": {"type": "string"},
            "old": {
                "type": ["string", "null"],
                "description": "For edit, use unique nonempty base text or a one-based inclusive start_line..end_line range.",
            },
            "new": {
                "type": ["string", "null"],
                "description": "Full text for create (missing file) or replace (existing file), or edit replacement.",
            },
            "from_path": {"type": ["string", "null"], "description": "Source path for rename only."},
            "start_line": {"type": ["integer", "null"], "minimum": 1},
            "end_line": {"type": ["integer", "null"], "minimum": 1},
        },
    }


def _group_edits(edits: Sequence[BatchEdit]) -> dict[str, list[BatchEdit]]:
    """Reserve both rename endpoints. Only independent anchors may share a file."""
    groups: dict[str, list[BatchEdit]] = {}
    reserved = set()
    for edit in edits:
        group = groups.setdefault(edit.path, [])
        if group and group[0].op == edit.op == "edit":
            group.append(edit)
            continue
        for path in (edit.path, edit.from_path):
            if path is not None:
                key = fold(path)
                if key in reserved:
                    raise ValueError(f"Conflicting batch edits for {path}")
                reserved.add(key)
        group.append(edit)
    return groups


def validate_batch_edits(edits: tuple[BatchEdit, ...]) -> None:
    """Validate immutable handoffs, including directly constructed edit batches."""
    if not isinstance(edits, tuple) or not all(isinstance(item, BatchEdit) for item in edits):
        raise ValueError("Expected a tuple of BatchEdit values")
    _group_edits(edits)


def parse_batch_edits(raw: object, *, allow_empty: bool = False) -> tuple[BatchEdit, ...]:
    if not isinstance(raw, list) or (not raw and not allow_empty):
        raise ValueError("Expected an edits array, nonempty for inline or completed edits")
    edits = []
    for row in raw:
        if not isinstance(row, Mapping):
            raise ValueError("Expected an edit object")
        try:
            edits.append(BatchEdit(**row))
        except TypeError as exc:
            raise ValueError("Invalid batch edit fields") from exc
    batch = tuple(edits)
    validate_batch_edits(batch)
    return batch


def _line_offsets(text: str, edits: list[BatchEdit]) -> dict[int, int]:
    """Index only requested boundaries, counting CRLF, LF and CR as in frozen context."""
    boundaries = {edit.start_line - 1 for edit in edits if edit.start_line is not None}
    boundaries.update(edit.end_line for edit in edits if edit.end_line is not None)
    if not boundaries:
        return {}
    offsets = {0: 0}
    last = max(boundaries)
    cursor = 0
    for number, line in enumerate(StringIO(text, newline=""), 1):
        cursor += len(line)
        if number in boundaries:
            offsets[number] = cursor
        if number == last:
            return offsets
    raise ValueError(f"Line range out of bounds in {edits[0].path}")


def _edit_span(text: str, offsets: Mapping[int, int], edit: BatchEdit) -> tuple[int, int, str]:
    """Compile an edit to a half-open character span in the unchanged base."""
    assert edit.new is not None
    if edit.op == "replace":
        return 0, len(text), edit.new
    if edit.old is not None:
        start = text.find(edit.old)
        if start < 0 or text.find(edit.old, start + 1) >= 0:
            raise ValueError(f"Missing or ambiguous anchor in {edit.path}")
        return start, start + len(edit.old), edit.new
    assert edit.start_line is not None and edit.end_line is not None
    start, end = offsets[edit.start_line - 1], offsets[edit.end_line]
    replacement = edit.new
    if replacement and not replacement.endswith(("\r", "\n")):
        for ending in ("\r\n", "\n", "\r"):
            if text.endswith(ending, start, end):
                replacement += ending
                break
    return start, end, replacement


def _replace_edits(data: bytes, edits: list[BatchEdit]) -> bytes:
    text = data.decode("utf-8")
    if "\0" in text:
        raise ValueError("Cannot edit binary data")
    offsets = _line_offsets(text, edits)
    spans = sorted(_edit_span(text, offsets, edit) for edit in edits)
    chunks = []
    cursor = 0
    for start, end, replacement in spans:
        if start < cursor:
            raise ValueError("Overlapping batch edit anchors")
        if text[start:end] == replacement:
            raise ValueError(f"Unchanged edit in {edits[0].path}")
        chunks.extend((text[cursor:start], replacement))
        cursor = end
    chunks.append(text[cursor:])
    updated = "".join(chunks).encode("utf-8")
    if updated == data:
        raise ValueError(f"Empty file delta in {edits[0].path}")
    return updated


def apply_batch_edits(files: Mapping[str, bytes], edits: Sequence[BatchEdit]) -> dict[str, bytes]:
    """Return a new snapshot. Callers supply regular files and enforce scope and modes."""
    result = dict(files)
    for path, group in _group_edits(edits).items():
        edit = group[0]
        if edit.op in ("create", "rename") and path in files:
            raise ValueError(f"Destination exists: {path}")
        source = edit.from_path or path
        if edit.op != "create" and source not in files:
            raise ValueError(f"Missing file: {source}")
        if edit.op == "create":
            assert edit.new is not None
            result[path] = edit.new.encode("utf-8")
        elif edit.op in ("replace", "edit"):
            result[path] = _replace_edits(files[path], group)
        elif edit.op == "delete":
            del result[path]
        else:
            result[path] = result.pop(source)
    if result == files:
        raise ValueError("Empty batch delta")
    return result


def check_python_syntax_batch(files: Mapping[str, bytes]) -> None:
    """Compile created and edited Python files without executing or writing bytecode."""
    for path, data in files.items():
        if path.endswith(".py"):
            compile(data, path, "exec", dont_inherit=True)


def _check_range(path: str, start: int | None, end: int | None) -> None:
    path = _path(path)
    if any(char in path for char in "*?:"):
        raise ValueError("Expected a literal file path for a line range")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ValueError("Expected a positive inclusive line range")


@dataclass(frozen=True)
class ContextRef:
    path: str
    start_line: int | None = None
    end_line: int | None = None

    def __post_init__(self) -> None:
        if self.start_line is None and self.end_line is None:
            if ":" in _path(self.path):
                raise ValueError("Expected a path without a line suffix")
        else:
            _check_range(self.path, self.start_line, self.end_line)


@dataclass(frozen=True)
class ContextRead:
    path: str
    start_line: int
    end_line: int

    def __post_init__(self) -> None:
        _check_range(self.path, self.start_line, self.end_line)


def parse_context_ref(raw: str) -> ContextRef:
    if not isinstance(raw, str):
        raise ValueError("Expected a context reference string")
    path, sep, lines = raw.partition(":")
    if not sep:
        return ContextRef(path)
    match = re.fullmatch(r"([1-9][0-9]*)-([1-9][0-9]*)", lines)
    if not match:
        raise ValueError("Expected path:start-end")
    return ContextRef(path, int(match[1]), int(match[2]))


def parse_context_reads(raw: object, *, allow_empty: bool = False) -> tuple[ContextRead, ...]:
    if not isinstance(raw, list) or (not raw and not allow_empty):
        raise ValueError("Expected a reads array, nonempty for need_context")
    reads = []
    for row in raw:
        if not isinstance(row, Mapping) or row.keys() != {"path", "start_line", "end_line"}:
            raise ValueError("Expected path, start_line and end_line")
        reads.append(ContextRead(**row))
    return tuple(reads)
