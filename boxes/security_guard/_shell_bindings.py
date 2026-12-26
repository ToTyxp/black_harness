"""Expand visible shell bindings across conditional execution paths."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
import re
from shlex import quote

from .defaults import SHELL_MAX_BINDING_STATES
from .shell_guard import ShellCommand, _ASSIGNMENT, _decode_word, decode_command


_VARIABLE = r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"
_NO_EXPANSION = r"\\[\s\S]|\x60[^\x60]*\x60|\$\$"
_WORD_VARIABLES = re.compile(r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|""" + _NO_EXPANSION + "|" + _VARIABLE)
_DOUBLE_VARIABLES = re.compile(_NO_EXPANSION + "|" + _VARIABLE)
_DOUBLE_QUOTE_ESCAPES = str.maketrans({char: "\\" + char for char in '"\\$`'})


def _expand_bound_word(word: str, bindings: dict[str, str]) -> str:
    def double_quoted(match: re.Match[str]) -> str:
        value = bindings.get(match[1] or match[2] or "")
        return match[0] if value is None else value.translate(_DOUBLE_QUOTE_ESCAPES)

    def expand(match: re.Match[str]) -> str:
        if match[0].startswith('"'):
            return _DOUBLE_VARIABLES.sub(double_quoted, match[0])
        value = bindings.get(match[1] or match[2] or "")
        if not value or any(char.isspace() or char in "*?[" for char in value):
            return match[0]
        return quote(value)

    return _WORD_VARIABLES.sub(expand, word)


def _expand_segment(
    segment: ShellCommand, home: Path, bindings: dict[str, str], assignment_export: bool,
) -> ShellCommand:
    sequential = bool(segment.words) and segment.assignments == len(segment.words) and not segment.redirects
    tokens = []
    for token in segment.tokens:
        word = _expand_bound_word(token.raw, bindings) if bindings and not token.heredoc else token.raw
        if sequential:
            _bind_assignment(word, bindings, home)
        tokens.append(replace(token, raw=word))
    if assignment_export:
        for token in tokens[1:]:
            _bind_assignment(token.raw, bindings, home)
    if tuple(tokens) == segment.tokens:
        return segment
    expanded = decode_command(tuple(tokens), home, segment.separator, segment.span, segment.syntax_ok)
    return replace(expanded, heredoc_quoted=segment.heredoc_quoted)


def _bind_assignment(word: str, bindings: dict[str, str], home: Path) -> None:
    assignment, literal = _decode_word(word, home)
    name, _, value = assignment.partition("=")
    if literal:
        bindings[name] = value
    else:
        bindings.pop(name, None)


def _next_states(
    scopes: tuple[frozenset[tuple[str, str]], ...], status: bool | None, bindings: dict[str, str],
    segment: ShellCommand, previous: str, raw: tuple[str, ...],
) -> Iterator[tuple[tuple[frozenset[tuple[str, str]], ...], bool | None]]:
    separator = segment.separator
    skipped = (previous == "&&" and status is False) or (previous == "||" and status is True)
    if not skipped:
        if previous != "|" and separator not in {"|", "&"}:
            scopes = scopes[:-1] + (frozenset(bindings.items()),)
        status = None
        if previous != "|" and segment.literal and not segment.redirects and raw in {("true",), ("false",)}:
            status = raw == ("true",)
    if separator == "(":
        scopes += (scopes[-1],)
    elif separator == ")" and len(scopes) > 1:
        scopes = scopes[:-1]
    if separator not in {"&&", "||"}:
        yield scopes, None
    elif status is None:
        yield scopes, True
        yield scopes, False
    else:
        yield scopes, status


def _bound_segments(
    segments: list[ShellCommand], home: Path, *, env: Mapping[str, str] | None = None,
) -> Iterator[set[tuple[ShellCommand, bool]]]:
    """Expand the visible words under each possible set of shell bindings."""
    states: set[tuple[tuple[frozenset[tuple[str, str]], ...], bool | None]] = {((frozenset((env or {}).items()),), None)}
    previous = ""
    for segment in segments:
        separator = segment.separator
        raw = tuple(token.raw for token in segment.tokens)
        assignment_export = (
            len(raw) > 1 and raw[0] == "export" and not segment.redirects
            and all(_ASSIGNMENT.match(word.replace("\\\n", "")) for word in raw[1:])
        )
        continuation = separator == "\n" and previous in {"&&", "||"} and not raw and not segment.redirects
        variants = set()
        next_states = set()
        for scopes, status in states:
            bindings = dict(scopes[-1])
            expanded = _expand_segment(segment, home, bindings, assignment_export)
            variants.add((expanded, assignment_export and expanded.literal))
            if continuation:
                next_states.add((scopes, status))
            else:
                next_states.update(_next_states(scopes, status, bindings, segment, previous, raw))
        if len(next_states) > SHELL_MAX_BINDING_STATES:
            yield set()
            return
        yield variants
        states = next_states
        if not continuation:
            previous = separator
