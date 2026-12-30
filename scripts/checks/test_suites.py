"""Load the test suite index and validate exclusive ownership of discovered tests."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping
from unicodedata import normalize


_PYTHON = ("tests/contracts", "tests/assembly")
_NODE = "bbx-observer/tests"
_DIRECTORIES = (*_PYTHON, _NODE)
_SUITE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int
    max_occ_class_tests: int


@dataclass(frozen=True)
class Suite:
    domain: str
    summary: str
    patterns: tuple[str, ...]
    files: tuple[str, ...]
    runtime: str


@dataclass(frozen=True)
class SuiteConfig:
    schema_version: int
    limits: Limits
    suites: Mapping[str, Suite]
    root: Path


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_constant(token: str) -> object:
    raise ValueError(f"invalid JSON constant: {token!r}")


def _loads_strict(raw: bytes) -> object:
    text = raw.decode("utf-8")
    return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)


def is_test_source_path(rel_posix: str) -> bool:
    """Recognize concrete repository-relative test sources, including helpers."""
    if any(char in rel_posix for char in "*?[]\\"):
        return False
    parts = rel_posix.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if parts[0] == "tests":
        return len(parts) >= 2 and parts[-1].endswith(".py")
    return "/".join(parts[:-1]) == _NODE and parts[-1].endswith(".test.mjs")


def is_test_module_name(token: str) -> bool:
    """Accept a concrete test module, optionally qualified by a class or method."""
    parts = token.split(".")
    return (
        len(parts) >= 3
        and parts[0] == "tests"
        and parts[1] in ("contracts", "assembly")
        and parts[2].startswith("test_")
        and len(parts[2]) > 5
        and all(part.isidentifier() for part in parts[2:])
    )


def _fields(value: object, expected: set[str], where: str) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != expected:
        raise ValueError(f"{where}: expected an object with fields {sorted(expected)}")
    return value


def _python_tests(parent: Path):
    """Follow the runner's package discovery without following directory symlinks."""
    for path in sorted(parent.iterdir()):
        if path.is_dir():
            if not path.is_symlink() and (path / "__init__.py").is_file():
                yield from _python_tests(path)
        elif fnmatchcase(path.name, "test_*.py") and path.stem.isidentifier() and path.is_file():
            yield path


def _candidates(root: Path) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    seen: dict[str, str] = {}
    for directory in _DIRECTORIES:
        parent = root / directory
        names: list[str] = []
        if parent.is_dir():
            if directory == _NODE:
                paths = (path for path in sorted(parent.iterdir())
                         if not path.name.startswith(".") and fnmatchcase(path.name, "*.test.mjs")
                         and path.is_file())
            else:
                paths = _python_tests(parent)
            for path in paths:
                name = path.relative_to(parent).as_posix()
                rel = f"{directory}/{name}"
                key = normalize("NFD", rel).casefold()
                if key in seen:
                    raise ValueError(f"NFD + casefold path collision: {seen[key]} and {rel}")
                seen[key] = rel
                names.append(name)
        result[directory] = tuple(names)
    return result


def _suite(suite_id: str, value: object, candidates: dict[str, tuple[str, ...]]) -> Suite:
    if not _SUITE_ID.fullmatch(suite_id):
        raise ValueError(f"invalid suite-id: {suite_id!r}")
    mapping = _fields(value, {"domain", "summary", "patterns"}, suite_id)
    domain = mapping["domain"]
    summary = mapping["summary"]
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError(f"{suite_id}: expected nonempty domain")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError(f"{suite_id}: expected nonempty summary")
    patterns = mapping["patterns"]
    if not isinstance(patterns, list) or not patterns:
        raise ValueError(f"{suite_id}: empty suite or invalid patterns array")
    files: set[str] = set()
    runtimes: set[str] = set()
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{suite_id}: empty or invalid pattern {pattern!r}")
        directory, _, glob = pattern.rpartition("/")
        if directory not in candidates or glob in ("", ".", "..") or "\\" in glob or "\x00" in glob:
            raise ValueError(f"{suite_id}: invalid test pattern {pattern!r}")
        # Nested package tests are discoverable, but filename globs cannot claim them.
        matches = {f"{directory}/{name}" for name in candidates[directory]
                   if "/" not in name and fnmatchcase(name, glob)}
        if not matches:
            raise ValueError(f"{suite_id}: pattern matches no test files: {pattern}")
        files.update(matches)
        runtimes.add("node" if directory == _NODE else "python")
    if len(runtimes) > 1:
        raise ValueError(f"{suite_id}: cannot mix Python and Node tests")
    return Suite(domain, summary, tuple(patterns), tuple(sorted(files)), next(iter(runtimes)))


def load_suites(root: Path) -> SuiteConfig:
    """Validate the entire index once and freeze its sorted relative file lists."""
    root = Path(root).resolve()
    source = root / "tests/suites.json"
    try:
        data = _loads_strict(source.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{source}: {exc}") from exc
    top = _fields(data, {"schema_version", "limits", "suites"}, "tests/suites.json")
    version = top["schema_version"]
    if type(version) is not int or version != 1:
        raise ValueError("schema_version must be the integer 1")
    limits_raw = _fields(top["limits"], {"max_file_bytes", "max_occ_class_tests"}, "limits")
    for key, value in limits_raw.items():
        if type(value) is not int or value <= 0:
            raise ValueError(f"limits.{key} must be a positive integer")
    entries = top["suites"]
    if not isinstance(entries, dict) or not entries:
        raise ValueError("suites must be a nonempty object")
    candidates = _candidates(root)
    suites: dict[str, Suite] = {}
    owners: dict[str, str] = {}
    for suite_id, value in sorted(entries.items()):
        suite = _suite(suite_id, value, candidates)
        for rel in suite.files:
            if rel in owners:
                raise ValueError(f"overlapping suites for {rel}: {owners[rel]} and {suite_id}")
            owners[rel] = suite_id
        suites[suite_id] = suite
    orphans = sorted(
        f"{directory}/{name}"
        for directory, names in candidates.items()
        for name in names
        if f"{directory}/{name}" not in owners
    )
    if orphans:
        raise ValueError("orphan test files: " + ", ".join(orphans))
    limits = Limits(
        max_file_bytes=limits_raw["max_file_bytes"],  # type: ignore[arg-type]
        max_occ_class_tests=limits_raw["max_occ_class_tests"],  # type: ignore[arg-type]
    )
    return SuiteConfig(version, limits, MappingProxyType(suites), root)


def resolve_suite_files(root: Path, config: SuiteConfig, suite_id: str) -> tuple[Path, ...]:
    """Return absolute paths from the validated snapshot in deterministic order."""
    if Path(root).resolve() != config.root:
        raise ValueError("suite configuration belongs to a different repository root")
    if suite_id not in config.suites:
        raise ValueError(f"unknown suite: {suite_id}")
    return tuple(config.root / rel for rel in config.suites[suite_id].files)
