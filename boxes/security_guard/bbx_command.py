"""Classify commands using the shared CLI grammar and identify trusted BBX entry points."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import sys
from types import MappingProxyType

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS, is_bbx_help_argv, parse_bbx_subcommand_args, validate_bbx_subcommand_options,
)
from contracts.ports.guard_contract import ExtractedBbxCommand
from contracts.primitives.runtime_env import DEFAULT_PLUGINS_DIR, resolve_host_home

from .policy import RUNS_ROOT, absolute, expand_path
from .shell_guard import PYTHON, ShellCommand, split_commands


BBX_NAMES = frozenset({"bbx", "bbx.py", "bbx_cli.py"})
# Publisher overrides do not grant trust to arbitrary executable paths.
_INSTALLED_RUNTIME = DEFAULT_PLUGINS_DIR + "/bbx-runtime"
_RELEASES = RUNS_ROOT + "/releases"
_RELEASE_ENTRIES = (("bin", "bbx"), ("assembly", "bbx_cli.py"))
_ASSEMBLY_ENTRY = Path(__file__).resolve().parents[2] / "assembly" / "bbx_cli.py"


@dataclass(frozen=True)
class BbxInvocation:
    parsed: ExtractedBbxCommand | None
    entry_paths: tuple[str, ...]
    repo_operand: str
    trusted: bool
    prefixed: bool


def _release_entry(path: Path, releases: Path) -> bool:
    if not path.is_relative_to(releases):
        return False
    parts = path.relative_to(releases).parts
    return len(parts) == 4 and parts[1] == "bbx-runtime" and parts[2:] in _RELEASE_ENTRIES


def _trusted_entry(raw: str, home: Path) -> bool:
    try:
        path = Path(os.path.abspath(raw))
        resolved = Path(raw).resolve(strict=True)
        real_home = home.resolve()
        # Normalize only HOME so an arbitrary link to a trusted entry cannot impersonate it.
        if path.is_relative_to(home):
            path = real_home / path.relative_to(home)
        installed = Path(expand_path(_INSTALLED_RUNTIME, real_home))
        releases = Path(expand_path(_RELEASES, real_home))
        if not resolved.is_file():
            return False
        if path == _ASSEMBLY_ENTRY:
            return resolved == _ASSEMBLY_ENTRY
        if _release_entry(path, releases):
            return resolved == path or (
                path.relative_to(releases).parts[0] == "current"
                and _release_entry(resolved, releases.resolve())
            )
        return path == installed / "bin" / "bbx" and (
            resolved == path or _release_entry(resolved, releases.resolve())
        )
    except (OSError, RuntimeError):
        return False


def bbx_words(words: tuple[str, ...]) -> tuple[tuple[str, ...], str]:
    """Return script argv and its optional Python interpreter."""
    if not words or not PYTHON.fullmatch(os.path.basename(words[0])):
        return words, ""
    python, *args = words
    while args and re.fullmatch(r"-[BEISs]+", args[0]):
        args.pop(0)
    if args[:1] == ["--"]:
        args.pop(0)
    return tuple(args), python


def _valid_args(subcommand: str, args: tuple[str, ...]) -> tuple[dict[str, str] | None, list[str]]:
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return None, []
    options, positionals = parse_bbx_subcommand_args(subcommand, args)
    if options is None:
        return None, []
    required = int(spec.repo) + sum(is_required for _, is_required in spec.positionals)
    if not required <= len(positionals) <= int(spec.repo) + len(spec.positionals):
        return None, []
    if validate_bbx_subcommand_options(subcommand, options, positionals=positionals):
        return None, []
    return options, positionals


def _interpreter_path(python: str, cwd: str, home: Path) -> str:
    if os.sep in python:
        return absolute(python, cwd, home)
    return shutil.which(python) or ""


def _trusted_interpreter(path: str) -> bool:
    system_python = shutil.which("python3", path=os.defpath)
    return bool(path) and os.path.realpath(path) in {
        os.path.realpath(candidate) for candidate in (sys.executable, system_python) if candidate
    }


def _entry_path(entry: str, python: str, cwd: str, home: Path) -> str:
    if os.sep in entry or python:
        return absolute(entry, cwd, home)
    return shutil.which(entry) or ""


def parse_invocation(segments: list[ShellCommand], cwd: str, home: Path) -> BbxInvocation | None:
    if len(segments) != 1 or not segments[0].literal or segments[0].redirects:
        return None
    segment = segments[0]
    argv, python = bbx_words(segment.words[segment.assignments:])
    if len(argv) < 2:
        return None
    entry = _entry_path(argv[0], python, cwd, home)
    trusted = bool(entry) and _trusted_entry(entry, home)
    if not trusted and (argv[0] != "bbx" or python):
        return None
    interpreter = _interpreter_path(python, cwd, home) if python else ""
    trusted = trusted and (not python or _trusted_interpreter(interpreter))
    entries = tuple(path for path in (interpreter, entry) if path)
    subcommand = argv[1]
    if is_bbx_help_argv(argv):
        parsed = ExtractedBbxCommand("help", MappingProxyType({}))
        return BbxInvocation(parsed, entries, "", trusted, bool(segment.assignments))
    options, positionals = _valid_args(subcommand, argv[2:])
    if options is None:
        return BbxInvocation(None, entries, "", trusted, bool(segment.assignments))
    spec = BBX_SUBCOMMANDS[subcommand]
    has_repo = spec.repo or (spec.positionals and spec.positionals[0][0] == "repo")
    if has_repo and positionals and not positionals[0]:
        return BbxInvocation(None, entries, "", trusted, bool(segment.assignments))
    repo = positionals[0] if has_repo and positionals else ""
    repo_path = os.path.realpath(absolute(repo, cwd, home)) if repo else ""
    parsed = ExtractedBbxCommand(subcommand, MappingProxyType(options), tuple(positionals), repo_path)
    return BbxInvocation(parsed, entries, repo, trusted, bool(segment.assignments))


def classify_bbx_command(command: str, cwd: str) -> ExtractedBbxCommand | None:
    if "\x00" in command:
        return None
    home = resolve_host_home()
    try:
        invocation = parse_invocation(split_commands(command, home), os.path.abspath(expand_path(cwd, home)), home)
    except (OSError, RuntimeError, ValueError):
        return None
    return invocation.parsed if invocation is not None else None
