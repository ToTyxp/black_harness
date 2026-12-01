"""Inspect visible shell words and paths without executing shell code."""

from __future__ import annotations

from dataclasses import dataclass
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
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})


@dataclass(frozen=True)
class ShellCommand:
    words: tuple[str, ...]
    redirects: tuple[tuple[str, str], ...]
    assignments: int
    literal: bool
    separator: str


def _decode_word(raw: str, home: Path) -> tuple[str, bool]:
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
    if raw.startswith("~/") or raw == "~":
        value = str(home) + value[1:]
    elif raw.startswith(("~", "=")):
        literal = False
    return value, literal


def split_commands(source: str, home: Path) -> list[ShellCommand]:
    """Parse shell segments, retaining redirects and the presence of shell expansion."""
    commands: list[ShellCommand] = []
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    pending = ""
    assignments = 0
    literal = True
    for token in _TOKEN.finditer(source):
        raw = token[0]
        if token.lastgroup == "comment":
            continue
        if token.lastgroup == "separator":
            commands.append(ShellCommand(tuple(words), tuple(redirects), assignments, literal and not pending, raw))
            words, redirects, pending, assignments, literal = [], [], "", 0, True
        elif token.lastgroup == "redirect":
            literal &= not pending
            pending = raw
        elif token.lastgroup == "word":
            value, word_literal = _decode_word(raw, home)
            if not value and raw == "\\\n":
                continue
            literal &= word_literal
            if pending:
                redirects.append((pending, value))
                pending = ""
            else:
                if len(words) == assignments and _ASSIGNMENT.match(raw.replace("\\\n", "")):
                    assignments += 1
                words.append(value)
        else:
            literal = False
    commands.append(ShellCommand(tuple(words), tuple(redirects), assignments, literal and not pending, ""))
    return commands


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


def git_invocation(args: tuple[str, ...]) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Separate Git global options from its operation and arguments."""
    options = []
    words = iter(args)
    for word in words:
        if not word.startswith("-"):
            return word, tuple(words), tuple(options)
        options.append(word)
        if word in _GIT_VALUE_OPTIONS:
            options.append(next(words, ""))
    return "", (), tuple(options)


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
