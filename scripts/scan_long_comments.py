#!/usr/bin/env python3
"""Rank Python comment blocks and docstrings by nonempty body lines without importing source files."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
from dataclasses import asdict, dataclass
import io
import json
from pathlib import Path
import sys
import tokenize


DEFAULT_PATHS = ('vocab', 'contracts', 'boxes', 'assembly', 'scripts', 'tests')
EXCLUDED = frozenset({'vendor', '__pycache__', '.git'})
DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Block:
    path: str
    kind: str
    start_line: int
    end_line: int
    lines: int


def _python_files(path: Path) -> Iterator[Path]:
    if path.is_symlink():
        return
    if path.is_dir():
        for child in path.iterdir():
            if child.name not in EXCLUDED:
                yield from _python_files(child)
    elif path.suffix == '.py' and path.is_file():
        yield path


def _targets(root: Path, paths: list[str] | None) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f'not a directory: {root}')
    files = set()
    for name in paths or DEFAULT_PATHS:
        path = root / name
        if not path.is_relative_to(root) or '..' in path.parts:
            raise ValueError(f'path must stay under --root: {name}')
        relative = path.relative_to(root)
        if EXCLUDED.intersection(relative.parts) or any((root / p).is_symlink() for p in relative.parents):
            continue
        if not path.exists():
            if paths is not None:
                raise ValueError(f'path does not exist: {name}')
            continue
        files.update(_python_files(path))
    return sorted(files)


def _comments(source: str, path: str) -> Iterator[Block]:
    start = end = count = 0
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        line, column = token.start
        if token.line[:column].strip() or (line == 1 and token.string.startswith('#!')):
            continue
        if not start or line != end + 1:
            if count:
                yield Block(path, 'comment', start, end, count)
            start, count = line, 0
        end = line
        # A bare # keeps the block contiguous but adds no body line.
        count += bool(token.string[1:].strip())
    if count:
        yield Block(path, 'comment', start, end, count)


def _docstrings(source: str, path: str) -> Iterator[Block]:
    for node in ast.walk(ast.parse(source, filename=path)):
        if not isinstance(node, DOCSTRING_OWNERS):
            continue
        body = ast.get_docstring(node, clean=False)
        if body is None:
            continue
        count = sum(bool(line.strip()) for line in body.splitlines())
        if count:
            expr = node.body[0]
            yield Block(path, 'docstring', expr.lineno, expr.end_lineno, count)


def _scan(root: Path, paths: list[str] | None, include_docstrings: bool, minimum: int) -> list[Block]:
    results = []
    for file in _targets(root, paths):
        path = file.relative_to(root).as_posix()
        try:
            with tokenize.open(file) as stream:
                source = stream.read()
            results.extend(block for block in _comments(source, path) if block.lines >= minimum)
            if include_docstrings:
                results.extend(block for block in _docstrings(source, path) if block.lines >= minimum)
        except (SyntaxError, tokenize.TokenError, UnicodeError, LookupError) as exc:
            raise ValueError(f'{path}: {exc}') from exc
    return sorted(results, key=lambda b: (-b.lines, b.path, b.start_line, b.kind))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1],
                        help='repository root (default: repository containing this script)')
    parser.add_argument('--paths', nargs='+', metavar='PATH',
                        help=f'files or directories under root (default: {" ".join(DEFAULT_PATHS)})')
    parser.add_argument('--min-lines', type=int, default=6, help='minimum nonempty body lines (default: 6)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--include-docstrings', action='store_true', default=True,
                      help='include module, class and function docstrings (default)')
    mode.add_argument('--comments-only', dest='include_docstrings', action='store_false',
                      help='scan only standalone # comment blocks')
    parser.add_argument('--json', action='store_true', help='print a JSON array')
    parser.add_argument('--top', type=int, metavar='N', help='show only the N longest blocks')
    args = parser.parse_args(argv)
    if args.min_lines < 1:
        parser.error('--min-lines must be positive')
    if args.top is not None and args.top < 0:
        parser.error('--top must be nonnegative')
    try:
        blocks = _scan(args.root.resolve(), args.paths, args.include_docstrings, args.min_lines)
    except (OSError, ValueError) as exc:
        print(f'{parser.prog}: {exc}', file=sys.stderr)
        return 1
    blocks = blocks[:args.top]
    if args.json:
        print(json.dumps([asdict(block) for block in blocks], ensure_ascii=False, indent=2))
    else:
        for block in blocks:
            print(f'{block.path}:{block.start_line}-{block.end_line}  {block.kind}  {block.lines} lines')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
