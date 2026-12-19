#!/usr/bin/env python3
"""Enforce single ownership of strict JSON and atomic file replacement."""

import argparse
import ast
from pathlib import Path

if __package__:
    from . import check_box_boundaries as boundaries
    from ._common import Finding, LAYERS
else:
    import check_box_boundaries as boundaries
    from _common import Finding, LAYERS


JSON_OWNER = "contracts/primitives/json_strict.py"
ATOMIC_OWNER = "contracts/primitives/atomic_io.py"
SCRIPTS = {"scripts/codex-mode.py", "scripts/publish-release.sh"}


def _persistent_temp(call):
    # delete is the ninth positional parameter of NamedTemporaryFile.
    values = list(call.args[8:9])
    for keyword in call.keywords:
        if keyword.arg == "delete":
            values.append(keyword.value)
        elif keyword.arg is None and isinstance(keyword.value, ast.Dict):
            values.extend(value for key, value in zip(keyword.value.keys, keyword.value.values)
                          if isinstance(key, ast.Constant) and key.value == "delete")
    return any(isinstance(value, ast.Constant) and not value.value for value in values)


def _index_allocations(tree):
    """A sized truncate immediately after opening a fresh scratch file only allocates space."""
    for block in ast.walk(tree):
        body = getattr(block, "body", None)
        if not isinstance(body, list):
            continue
        for assignment, statement in zip(body, body[1:]):
            match assignment, statement:
                case (
                    ast.Assign(targets=[target], value=ast.Call(
                        func=ast.Attribute(attr="enter_context"), args=[ast.Call(func=ast.Name(id="TemporaryFile"))],
                    )),
                    ast.Expr(value=ast.Call(func=ast.Attribute(value=stream, attr="truncate"), args=[_]) as call),
                ) if ast.unparse(target) == ast.unparse(stream):
                    yield call


def findings(file, source, offset=0):
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError as exc:
        yield Finding(file, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        return
    aliases = boundaries._call_aliases(tree, ("mkstemp", "NamedTemporaryFile", "truncate"))
    allocations = set(_index_allocations(tree)) if file == JSON_OWNER else set()
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules = [node.module]
        elif isinstance(node, ast.Call):
            name = boundaries._call_name(node.func, aliases)
            module = boundaries._dynamic_import(node, name)
            if module is not None:
                modules = [module]
            if file != ATOMIC_OWNER and (
                name == "mkstemp" or (name == "NamedTemporaryFile" and _persistent_temp(node))
                or (name == "truncate" and node not in allocations)
            ):
                yield Finding(file, offset + node.lineno, f"forbidden {name} call", f"use {ATOMIC_OWNER}")
        if file != JSON_OWNER:
            for module in modules:
                if module.partition(".")[0] == "json" or module == boundaries.UNRESOLVED_IMPORT:
                    yield Finding(file, offset + node.lineno, f"forbidden import {module!r}", f"use {JSON_OWNER}")


def scan_repository(root: Path, paths=None) -> list[Finding]:
    root = root.resolve()
    selected = [(root / path).resolve() for path in paths or ()]
    issues = []
    scanned = 0
    for path in boundaries._iter_repo_files(root):
        rel = path.relative_to(root)
        file = rel.as_posix()
        if selected:
            if not any(path.is_relative_to(base) for base in selected):
                continue
        elif rel.parts[0] not in LAYERS and file not in SCRIPTS:
            continue
        hook = not path.suffix and path.parent.name == "hooks"
        if not hook and path.suffix not in {".py", ".sh"}:
            continue
        try:
            source, _, shell = boundaries._read_source(path, check_text=True)
            snippets = boundaries._python_heredocs(source) if shell else [(source, 0)]
            for snippet, offset in snippets:
                scanned += 1
                issues.extend(findings(file, snippet, offset))
        except (OSError, SyntaxError, ValueError, LookupError) as exc:
            issues.append(Finding(file, 1, f"cannot scan source: {exc}", "repair source encoding"))
    if not scanned:
        issues.append(Finding(".", 1, "zero Python sources scanned", "check the selected paths"))
    return sorted(issues, key=lambda issue: (issue.file, issue.line, issue.invariant))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--paths", type=Path, nargs="+", help="scan only these files or directories under root")
    args = parser.parse_args(argv)
    issues = scan_repository(args.root, args.paths)
    for issue in issues:
        print(issue.format("primitives-ssot"))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
