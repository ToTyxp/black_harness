#!/usr/bin/env python3
"""Enforce single ownership of strict JSON, atomic replacement and path algebra."""

import argparse
import ast
from collections import defaultdict
from pathlib import Path

if __package__:
    from . import check_box_boundaries as boundaries
    from ._common import Finding, LAYERS
else:
    import check_box_boundaries as boundaries
    from _common import Finding, LAYERS


JSON_OWNER = "contracts/primitives/json_strict.py"
ATOMIC_OWNER = "contracts/primitives/atomic_io.py"
PATH_OWNER = "contracts/primitives/path_rules.py"
_PATH_ALGORITHMS = {
    "compile_scope", "allows_path", "scope_contains", "strict_shrink", "write_scopes_overlap",
    "conflicts_path", "matches_path_globs", "matches_protected_globs", "wildcard", "common_leaf",
    "may_overlap", "within_scope", "is_subscope", "scope_patterns", "is_metadata_path",
}
SCRIPTS = {"scripts/codex-mode.py", "scripts/publish-release.sh"}


def _path_engine(node):
    name = node.name.lstrip("_")
    if name in _PATH_ALGORITHMS or (
        any(word in name for word in ("glob", "wildcard", "pattern", "scope"))
        and any(word in name for word in ("overlap", "intersect"))
    ):
        return True
    # Recognize renamed component scans and wildcard product searches.
    literals = {part.value for part in ast.walk(node)
                if isinstance(part, ast.Constant) and isinstance(part.value, str)}
    if not literals.intersection({"*", "**", "*?", "*?["}):
        return False
    calls = {boundaries._call_name(part.func, {}) for part in ast.walk(node) if isinstance(part, ast.Call)}
    return (
        {"split", "zip"} <= calls and "/" in literals and "**" in literals
        or {"popleft", "appendleft"} <= calls and "*" in literals
    )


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


def _called_primitives(tree, rel):
    """Resolve direct calls through imported functions, modules and package aliases."""
    imports = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = boundaries._resolve_import_module(rel.parts, node)[0][0]
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.partition(".")[0]
                imports[name] = alias.name if alias.asname else name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        attrs = []
        while isinstance(func, ast.Attribute):
            attrs.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name) and func.id in imports:
            target = ".".join((imports[func.id], *reversed(attrs)))
            module = target.rpartition(".")[0]
            if module.startswith("contracts.primitives."):
                yield module


def _caller(rel):
    if rel.parts[0] == "boxes":
        return "/".join(rel.parts[:2])
    # Each outer domain contract consumes the primitives sublayer independently.
    if rel.parts[0] == "contracts":
        return rel.as_posix()
    return rel.parts[0]


def findings(file, source, offset=0, *, callers=None, report=True):
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError as exc:
        if report:
            yield Finding(file, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        return
    if callers is not None:
        rel = Path(file)
        for module in _called_primitives(tree, rel):
            callers[module].add(_caller(rel))
    if not report:
        return
    aliases = boundaries._call_aliases(tree, ("mkstemp", "NamedTemporaryFile", "truncate", "normalize"))
    allocations = set(_index_allocations(tree)) if file == JSON_OWNER else set()
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules = [node.module]
            if node.module in {"glob", "pathlib"} and any(alias.name == "fnmatch" for alias in node.names):
                modules.append("fnmatch")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and file != PATH_OWNER:
            if _path_engine(node):
                yield Finding(file, offset + node.lineno, f"duplicate path algorithm {node.name}", f"use {PATH_OWNER}")
        elif isinstance(node, ast.Call):
            name = boundaries._call_name(node.func, aliases)
            if file != PATH_OWNER and name == "normalize":
                form = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "form"), None)
                if isinstance(form, ast.Constant) and form.value == "NFD":
                    yield Finding(file, offset + node.lineno, "private NFD normalization", f"use {PATH_OWNER}")
            module = boundaries._dynamic_import(node, name)
            if module is not None:
                modules = [module]
            if file != ATOMIC_OWNER and (
                name == "mkstemp" or (name == "NamedTemporaryFile" and _persistent_temp(node))
                or (name == "truncate" and node not in allocations)
            ):
                yield Finding(file, offset + node.lineno, f"forbidden {name} call", f"use {ATOMIC_OWNER}")
        for module in modules:
            root = module.partition(".")[0]
            if root == "fnmatch" and file != PATH_OWNER:
                yield Finding(file, offset + node.lineno, f"forbidden import {module!r}", f"use {PATH_OWNER}")
            if file != JSON_OWNER and (root == "json" or module == boundaries.UNRESOLVED_IMPORT):
                yield Finding(file, offset + node.lineno, f"forbidden import {module!r}", f"use {JSON_OWNER}")


def scan_repository(root: Path, paths=None) -> list[Finding]:
    root = root.resolve()
    selected = [(root / path).resolve() for path in paths or ()]
    issues = []
    scanned = 0
    primitives = {}
    callers = defaultdict(set)
    for path in boundaries._iter_repo_files(root):
        rel = path.relative_to(root)
        file = rel.as_posix()
        production = rel.parts[0] in LAYERS or file in SCRIPTS
        # Path filters restrict diagnostics, but reuse evidence spans the repository.
        report = any(path.is_relative_to(base) for base in selected) if selected else production
        if not report and not production:
            continue
        hook = not path.suffix and path.parent.name == "hooks"
        if not hook and path.suffix not in {".py", ".sh"}:
            continue
        primitive = rel.parts[:2] == ("contracts", "primitives")
        if report and primitive and path.suffix == ".py" and path.name != "__init__.py":
            primitives[".".join(rel.with_suffix("").parts)] = file
        try:
            source, _, shell = boundaries._read_source(path, check_text=True)
            snippets = boundaries._python_heredocs(source) if shell else [(source, 0)]
            for snippet, offset in snippets:
                scanned += int(report)
                issues.extend(findings(file, snippet, offset, report=report,
                                       callers=callers if production and not primitive else None))
        except (OSError, SyntaxError, ValueError, LookupError) as exc:
            if report:
                issues.append(Finding(file, 1, f"cannot scan source: {exc}", "repair source encoding"))
    for module, file in primitives.items():
        if len(callers[module]) < 2:
            issues.append(Finding(file, 1, f"{module} requires at least two independent production callers",
                                  "keep private logic in its owning box or layer"))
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
