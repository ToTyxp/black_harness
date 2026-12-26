"""Inspect visible shell words and paths without executing shell code."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from .policy import absolute


_TOKEN = re.compile(
    r"(?P<comment>(?<![^\s;&|()\n])#[^\n]*)"
    r"|(?P<redirect>&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))"
    r"|(?P<separator>&&|\|\||[;&|()\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\x60[^\x60]*\x60|\\[\s\S]|[^\s;|&<>()'"\x60\\])+)"""
    r"|(?P<other>[^\t ]|\r)"
)
_WORD_PART = re.compile(r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^'"\\]""")
_DOUBLE_ESCAPE = re.compile(r'\\(["\\$\x60\n])')
_ACTIVE_CHARACTER = re.compile(r'(?<!\\)(?:\\\\)*[$\x60]')
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_EMBEDDED_PATH = re.compile(r"""(?:^|[\s'"\x60(,])((?:/|~/|\.\.?/|\$\{?[A-Za-z_])[^'"\x60\s(),;]+)""")
PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
SHELLS = frozenset({"sh", "bash", "zsh"})
SHELL_EVAL = re.compile(r"-[eluvx]*c")
WRAPPERS = frozenset({"env", "command", "exec", "time", "nohup"})


@dataclass(frozen=True)
class ShellWord:
    raw: str
    operator: str = ""

    @property
    def heredoc(self) -> bool:
        return self.operator.lstrip("0123456789") in {"<<", "<<-"}


@dataclass(frozen=True)
class ShellCommand:
    words: tuple[str, ...]
    redirects: tuple[tuple[str, str], ...]
    assignments: int
    literal: bool
    separator: str
    tokens: tuple[ShellWord, ...]
    span: tuple[int, int] = field(compare=False)
    syntax_ok: bool = True
    heredoc_quoted: bool = False


def _decode_word(raw: str, home: Path, *, delimiter: bool = False) -> tuple[str, bool]:
    parts: list[str] = []
    literal = True
    for match in _WORD_PART.finditer(raw):
        piece = match[0]
        if piece.startswith("'"):
            parts.append(piece[1:-1])
        elif piece.startswith('"'):
            literal &= _ACTIVE_CHARACTER.search(piece) is None
            parts.append(_DOUBLE_ESCAPE.sub(lambda escaped: escaped[1].removesuffix("\n"), piece[1:-1]))
        elif piece.startswith("\\"):
            parts.append(piece[1:].removesuffix("\n"))
        else:
            parts.append(piece)
            literal &= piece not in "$\x60*?[]{}!"
    value = "".join(parts)
    if delimiter:
        return value, True
    if raw.startswith("~/") or raw == "~":
        value = str(home) + value[1:]
    elif raw.startswith(("~", "=")):
        literal = False
    return value, literal


def decode_command(
    tokens: tuple[ShellWord, ...], home: Path, separator: str, span: tuple[int, int], syntax_ok: bool,
) -> ShellCommand:
    words = []
    redirects = []
    assignments = 0
    literal = syntax_ok
    for token in tokens:
        value, word_literal = _decode_word(token.raw, home, delimiter=token.heredoc)
        literal &= word_literal
        if token.operator:
            redirects.append((token.operator, value))
        else:
            if len(words) == assignments and _ASSIGNMENT.match(token.raw.replace("\\\n", "")):
                assignments += 1
            words.append(value)
    return ShellCommand(tuple(words), tuple(redirects), assignments, literal, separator, tokens, span, syntax_ok)


def _consume_body(source: str, cursor: int, delimiter: str, strip_tabs: bool) -> tuple[int, bool]:
    while cursor < len(source):
        end = source.find("\n", cursor)
        line = source[cursor:] if end < 0 else source[cursor:end]
        cursor = len(source) if end < 0 else end + 1
        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
            return cursor, True
    return cursor, False


def split_commands(source: str, home: Path) -> list[ShellCommand]:
    """Tokenize once. Here-documents start at the next newline, in redirect order."""
    commands: list[ShellCommand] = []
    tokens: list[ShellWord] = []
    documents: list[tuple[int, ShellWord]] = []
    pending = ""
    valid = True
    start = cursor = 0
    while True:
        match = _TOKEN.search(source, cursor)
        kind = match.lastgroup if match else "end"
        raw = match[0] if match else ""
        cursor = match.end() if match else len(source)
        if kind in {"separator", "end"}:
            span = (start, match.start() if match else cursor)
            commands.append(decode_command(tuple(tokens), home, raw, span, valid and not pending))
            if raw in {"\n", ""}:
                for index, document in documents:
                    command = commands[index]
                    delimiter, _ = _decode_word(document.raw, home, delimiter=True)
                    cursor, closed = _consume_body(source, cursor, delimiter, document.operator.endswith("-"))
                    quoted = any(char in document.raw.replace("\\\n", "") for char in "'\"\\")
                    ok = command.syntax_ok and quoted and closed
                    commands[index] = replace(command, literal=command.literal and ok, syntax_ok=ok, heredoc_quoted=ok)
                documents.clear()
            if not match:
                return commands
            tokens, pending, valid, start = [], "", True, cursor
        elif kind == "redirect":
            valid &= not pending
            pending = raw
        elif kind == "word" and raw != "\\\n":
            word = ShellWord(raw, pending)
            tokens.append(word)
            if word.heredoc:
                documents.append((len(commands), word))
            pending = ""
        elif kind == "other":
            valid = False


def visible_execution(segment: ShellCommand) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Expose programs behind ordinary wrappers for conservative host decisions."""
    words = segment.words[segment.assignments:]
    directories = []
    while words and os.path.basename(words[0]) in WRAPPERS:
        wrapper, *tail = words
        words = tuple(tail)
        program = os.path.basename(wrapper)
        while words and words[0].startswith("-"):
            flag, *tail = words
            words = tuple(tail)
            if flag == "--":
                break
            if program == "env":
                if flag in ("-u", "--unset"):
                    words = words[1:]
                elif flag in ("-C", "--chdir") and words:
                    directories.append(words[0])
                    words = words[1:]
                elif flag.startswith("--chdir="):
                    directories.append(flag.partition("=")[2])
            if program == "command" and flag in ("-v", "-V"):
                return (), tuple(directories)
        if program == "env":
            while words and _ASSIGNMENT.match(words[0]):
                words = words[1:]
    return words, tuple(directories)


def path_candidates(word: str, cwd: str, home: Path) -> set[str]:
    """Find operands including path-valued options and visible brace alternatives."""
    if not word:
        return set()
    values = {word}
    if "=" in word:
        values.update(part for part in word.split("=")[1:] if part)
    values.update(match[1] for match in _EMBEDDED_PATH.finditer(word))
    for value in tuple(values):
        expanded = os.path.expandvars(value)
        values.add(expanded)
        if expanded.startswith("file://"):
            values.add(unquote(urlsplit(expanded).path))
        if "{" in expanded and "}" in expanded:
            prefix, _, suffix = expanded.partition("{")
            alternatives, _, tail = suffix.partition("}")
            values.update(prefix + alternative + tail for alternative in alternatives.split(","))
    return {absolute(value, cwd, home) for value in values}
