"""Expand visible shell bindings across conditional execution paths."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
import re
from shlex import quote

from .defaults import SHELL_MAX_BINDING_STATES
from .shell_guard import ShellCommand, _ASSIGNMENT, _TOKEN, _decode_word, split_commands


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
    source: str,
    start: int,
    end: int,
    words: list[re.Match[str]],
    segment: ShellCommand,
    home: Path,
    bindings: dict[str, str],
    assignment_export: bool,
) -> ShellCommand:
    sequential = bool(segment.words) and segment.assignments == len(segment.words) and not segment.redirects
    cursor = start
    fragments = []
    exported: list[str] = []
    for index, token in enumerate(words):
        raw = token[0]
        word = _expand_bound_word(raw, bindings) if bindings else raw
        if sequential:
            _bind_assignment(word, bindings, home)
        elif assignment_export and index:
            exported.append(word)
        if word != raw:
            fragments.extend((source[cursor:token.start()], word))
            cursor = token.end()
    for word in exported:
        _bind_assignment(word, bindings, home)
    if not fragments:
        return segment
    fragments.append(source[cursor:end])
    expanded = split_commands("".join(fragments), home)[0]
    return replace(expanded, separator=segment.separator)


def _bind_assignment(word: str, bindings: dict[str, str], home: Path) -> None:
    assignment, literal = _decode_word(word, home)
    name, _, value = assignment.partition("=")
    if literal:
        bindings[name] = value
    else:
        bindings.pop(name, None)


def _bound_segments(
    source: str, segments: list[ShellCommand], home: Path, *, env: Mapping[str, str] | None = None,
) -> Iterator[set[tuple[ShellCommand, bool]]]:
    """Expand the visible words under each possible set of shell bindings."""
    tokens = iter(_TOKEN.finditer(source))
    states: set[tuple[tuple[frozenset[tuple[str, str]], ...], bool | None]] = {((frozenset((env or {}).items()),), None)}
    start = 0
    previous = ""
    for segment in segments:
        end = len(source)
        raw_words = []
        for token in tokens:
            if token.lastgroup == "separator":
                end = token.start()
                break
            if token.lastgroup == "word" and token[0] != "\\\n":
                raw_words.append(token)
        separator = segment.separator
        raw = tuple(token[0] for token in raw_words)
        assignment_export = (
            len(raw) > 1 and raw[0] == "export" and not segment.redirects
            and all(_ASSIGNMENT.match(word.replace("\\\n", "")) for word in raw[1:])
        )
        continuation = separator == "\n" and previous in {"&&", "||"} and not raw and not segment.redirects
        variants = set()
        next_states = set()
        for scopes, status in states:
            bindings = dict(scopes[-1])
            expanded = _expand_segment(source, start, end, raw_words, segment, home, bindings, assignment_export)
            variants.add((expanded, assignment_export and expanded.literal))
            # Continue the same conditional across a newline following && or ||.
            if continuation:
                next_states.add((scopes, status))
                continue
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
                next_states.add((scopes, None))
            elif status is None:
                next_states.update(((scopes, True), (scopes, False)))
            else:
                next_states.add((scopes, status))
        if len(next_states) > SHELL_MAX_BINDING_STATES:
            yield set()
            return
        yield variants
        states = next_states
        start = end + len(separator)
        if not continuation:
            previous = separator
