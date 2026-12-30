"""Load the test suite index and validate exclusive ownership of discovered tests."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping
from unicodedata import normalize

from contracts.primitives.json_strict import loads_strict


_PYTHON = ('tests/contracts', 'tests/assembly')
_NODE = 'bbx-observer/tests'
_DIRECTORIES = (*_PYTHON, _NODE)
_SUITE_ID = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')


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


@dataclass(frozen=True)
class SuiteConfig:
    schema_version: int
    limits: Limits
    suites: Mapping[str, Suite]
    root: Path


def is_test_source_path(rel_posix: str) -> bool:
    """Recognize concrete repository-relative test sources, including helpers."""
    if any(char in rel_posix for char in '*?[]\\'):
        return False
    parts = rel_posix.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return False
    if parts[0] == 'tests':
        return len(parts) >= 2 and parts[-1].endswith('.py')
    return '/'.join(parts[:-1]) == _NODE and parts[-1].endswith('.test.mjs')


def is_test_module_name(token: str) -> bool:
    """Accept a concrete test module, optionally qualified by a class or method."""
    parts = token.split('.')
    return (len(parts) >= 3 and parts[0] == 'tests' and parts[1] in ('contracts', 'assembly')
            and parts[2].startswith('test_') and all(part.isidentifier() for part in parts[2:]))


def _fields(value, expected, where):
    if not isinstance(value, dict) or value.keys() != expected:
        raise ValueError(f'{where}: expected an object with fields {sorted(expected)}')


def _candidates(root: Path) -> dict[str, tuple[str, ...]]:
    result = {}
    seen = {}
    for directory in _DIRECTORIES:
        parent = root / directory
        names = []
        if parent.is_dir():
            for path in sorted(parent.iterdir()):
                name = path.name
                if directory == _NODE:
                    candidate = not name.startswith('.') and fnmatchcase(name, '*.test.mjs')
                else:
                    candidate = fnmatchcase(name, 'test_*.py') and path.stem.isidentifier()
                if not candidate or not path.is_file():
                    continue
                rel = f'{directory}/{name}'
                key = normalize('NFD', rel).casefold()
                if key in seen:
                    raise ValueError(f'NFD + casefold path collision: {seen[key]} and {rel}')
                seen[key] = rel
                names.append(name)
        result[directory] = tuple(names)
    return result


def _suite(suite_id, value, candidates):
    if not _SUITE_ID.fullmatch(suite_id):
        raise ValueError(f'invalid suite-id: {suite_id!r}')
    _fields(value, {'domain', 'summary', 'patterns'}, suite_id)
    for field in ('domain', 'summary'):
        if not isinstance(value[field], str) or not value[field].strip():
            raise ValueError(f'{suite_id}: expected nonempty {field}')
    patterns = value['patterns']
    if not isinstance(patterns, list) or not patterns:
        raise ValueError(f'{suite_id}: empty suite or invalid patterns array')
    files = set()
    runtimes = set()
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f'{suite_id}: empty or invalid pattern {pattern!r}')
        directory, _, glob = pattern.rpartition('/')
        if directory not in candidates or glob in ('', '.', '..') or '\\' in glob or '\x00' in glob:
            raise ValueError(f'{suite_id}: invalid test pattern {pattern!r}')
        matches = {f'{directory}/{name}' for name in candidates[directory] if fnmatchcase(name, glob)}
        if not matches:
            raise ValueError(f'{suite_id}: pattern matches no test files: {pattern}')
        files.update(matches)
        runtimes.add('Node' if directory == _NODE else 'Python')
    if len(runtimes) > 1:
        raise ValueError(f'{suite_id}: cannot mix Python and Node tests')
    return Suite(value['domain'], value['summary'], tuple(patterns), tuple(sorted(files)))


def load_suites(root: Path) -> SuiteConfig:
    """Validate the entire index once and freeze its sorted relative file lists."""
    root = Path(root).resolve()
    source = root / 'tests/suites.json'
    try:
        data = loads_strict(source.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f'{source}: {exc}') from exc
    _fields(data, {'schema_version', 'limits', 'suites'}, 'tests/suites.json')
    version = data['schema_version']
    if type(version) is not int or version != 1:
        raise ValueError('schema_version must be the integer 1')
    limits = data['limits']
    _fields(limits, {'max_file_bytes', 'max_occ_class_tests'}, 'limits')
    for key, value in limits.items():
        if type(value) is not int or value <= 0:
            raise ValueError(f'limits.{key} must be a positive integer')
    entries = data['suites']
    if not isinstance(entries, dict) or not entries:
        raise ValueError('suites must be a nonempty object')
    candidates = _candidates(root)
    suites = {}
    owners = {}
    for suite_id, value in sorted(entries.items()):
        suite = _suite(suite_id, value, candidates)
        for rel in suite.files:
            if rel in owners:
                raise ValueError(f'overlapping suites for {rel}: {owners[rel]} and {suite_id}')
            owners[rel] = suite_id
        suites[suite_id] = suite
    orphans = sorted(f'{directory}/{name}' for directory, names in candidates.items()
                     for name in names if f'{directory}/{name}' not in owners)
    if orphans:
        raise ValueError('orphan test files: ' + ', '.join(orphans))
    return SuiteConfig(version, Limits(**limits), MappingProxyType(suites), root)


def resolve_suite_files(root: Path, config: SuiteConfig, suite_id: str) -> tuple[Path, ...]:
    """Return absolute paths from the validated snapshot in deterministic order."""
    if Path(root).resolve() != config.root:
        raise ValueError('suite configuration belongs to a different repository root')
    if suite_id not in config.suites:
        raise ValueError(f'unknown suite: {suite_id}')
    return tuple(config.root / rel for rel in config.suites[suite_id].files)
