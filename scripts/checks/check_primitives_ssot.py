#!/usr/bin/env python3
"""Enforce single ownership of strict JSON, atomic replacement, paths, runtime environment and source metrics."""

import argparse
import ast
from collections import defaultdict
from pathlib import Path

if __package__:
    from ._common import (
        Finding, LAYERS, UNRESOLVED_IMPORT, call_aliases, call_name, dynamic_import, iter_repo_files,
        python_heredocs, read_source, resolve_base_import,
    )
else:
    from _common import (
        Finding, LAYERS, UNRESOLVED_IMPORT, call_aliases, call_name, dynamic_import, iter_repo_files,
        python_heredocs, read_source, resolve_base_import,
    )


JSON_OWNER = "contracts/primitives/json_strict.py"
ATOMIC_OWNER = "contracts/primitives/atomic_io.py"
PATH_OWNER = "contracts/primitives/path_rules.py"
ENV_OWNER = "contracts/primitives/runtime_env.py"
METRICS_OWNER = "contracts/primitives/source_metrics.py"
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
    calls = {call_name(part.func, {}) for part in ast.walk(node) if isinstance(part, ast.Call)}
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


def _called_primitives(nodes, rel):
    """Resolve direct calls through imported functions, modules and package aliases."""
    imports = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            module = resolve_base_import(rel.parts, node)
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.partition(".")[0]
                imports[name] = alias.name if alias.asname else name
    for node in nodes:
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


def _env_key(node, keys):
    if isinstance(node, ast.Name):
        return keys.get(node.id, "")
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return node.value.decode("ascii", "replace")
    if isinstance(node, ast.JoinedStr) and node.values:
        return _env_key(node.values[0], keys)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _env_key(node.left, keys) + _env_key(node.right, keys)
    return ""


def _environment(node, aliases):
    name = call_name(node, aliases)
    if name in ("environ", "environb", "env") or name and name.endswith("_env"):
        return True
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "copy":
            return _environment(node.func.value, aliases)
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
            return _environment(node.args[0], aliases)
    return False


def _environment_violation(node, aliases, keys):
    key = ""
    if isinstance(node, ast.Call):
        name = call_name(node.func, aliases)
        if name in ("getenv", "getenvb") or (
            name in ("get", "pop", "setdefault", "__getitem__") and isinstance(node.func, ast.Attribute)
            and _environment(node.func.value, aliases)
        ):
            arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "key"), None)
            key = _env_key(arg, keys)
            if name == "pop" and key.startswith("GIT_"):
                return "private Git environment cleanup"
    elif isinstance(node, ast.Subscript) and _environment(node.value, aliases):
        if isinstance(node.ctx, ast.Load):
            key = _env_key(node.slice, keys)
        if isinstance(node.ctx, ast.Del) and _env_key(node.slice, keys).startswith("GIT_"):
            return "private Git environment cleanup"
    elif isinstance(node, ast.Compare):
        if isinstance(node.ops[0], (ast.In, ast.NotIn)) and _environment(node.comparators[0], aliases):
            key = _env_key(node.left, keys)
    elif isinstance(node, (ast.comprehension, ast.For)):
        # Command guards inspect GIT_ arguments too. Only flag iteration that filters keys.
        filters = node.ifs if isinstance(node, ast.comprehension) else [
            stmt.test for stmt in node.body if isinstance(stmt, ast.If)
        ]
        for test in filters:
            for part in ast.walk(test):
                if (isinstance(part, ast.Call) and call_name(part.func, aliases) == "startswith"
                        and part.args and any(_env_key(arg, keys) == "GIT_" for arg in ast.walk(part.args[0]))):
                    return "private Git environment cleanup"
    if key.startswith(("BBX_", "CODEX_")):
        return f"direct environment read {key}"


def findings(file, source, offset=0, *, callers=None, report=True):
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError as exc:
        if report:
            yield Finding(file, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        return
    nodes = tuple(ast.walk(tree))
    if callers is not None:
        rel = Path(file)
        for module in _called_primitives(nodes, rel):
            callers[module].add(_caller(rel))
    if not report:
        return
    aliases = call_aliases(nodes, ("mkstemp", "NamedTemporaryFile", "truncate", "normalize",
                                   "getenv", "getenvb", "environ", "environb"))
    # Release tooling has its own host inputs. Runtime ownership covers the four production layers.
    check_env = file != ENV_OWNER and file.partition("/")[0] in LAYERS
    keys = {}
    if check_env:
        for stmt in nodes:
            if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                value = stmt.value
                if _environment(value, aliases):
                    aliases[target.id] = "environ"
                elif (isinstance(value, ast.Attribute) and value.attr in ("get", "pop", "setdefault", "__getitem__")
                      and _environment(value.value, aliases)):
                    aliases[target.id] = "getenv"
                elif (key := _env_key(value, keys)).startswith(("BBX_", "CODEX_", "GIT_")):
                    keys[target.id] = key
    for node in nodes:
        if check_env and (violation := _environment_violation(node, aliases, keys)):
            line = node.target.lineno if isinstance(node, ast.comprehension) else node.lineno
            yield Finding(file, offset + line, violation, f"use {ENV_OWNER}")
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules = [node.module]
            if node.module in {"glob", "pathlib"} and any(alias.name == "fnmatch" for alias in node.names):
                modules.append("fnmatch")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if file != METRICS_OWNER and node.name.lstrip("_") in {"collect_hotspot_advisories", "peak_function_cc"}:
                yield Finding(file, offset + node.lineno, f"duplicate source metric {node.name}", f"use {METRICS_OWNER}")
            if file != PATH_OWNER and _path_engine(node):
                yield Finding(file, offset + node.lineno, f"duplicate path algorithm {node.name}", f"use {PATH_OWNER}")
        elif isinstance(node, ast.Call):
            name = call_name(node.func, aliases)
            if file != PATH_OWNER and name == "normalize":
                form = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "form"), None)
                if isinstance(form, ast.Constant) and form.value == "NFD":
                    yield Finding(file, offset + node.lineno, "private NFD normalization", f"use {PATH_OWNER}")
            module = dynamic_import(node, name)
            if module is not None:
                modules = [module]
            if file != ATOMIC_OWNER and (
                name == "mkstemp" or (name == "NamedTemporaryFile" and _persistent_temp(node))
                or name == "truncate"
            ):
                yield Finding(file, offset + node.lineno, f"forbidden {name} call", f"use {ATOMIC_OWNER}")
        for module in modules:
            root = module.partition(".")[0]
            if root == "fnmatch" and file != PATH_OWNER:
                yield Finding(file, offset + node.lineno, f"forbidden import {module!r}", f"use {PATH_OWNER}")
            if file != JSON_OWNER and (root == "json" or module == UNRESOLVED_IMPORT):
                yield Finding(file, offset + node.lineno, f"forbidden import {module!r}", f"use {JSON_OWNER}")


def scan_repository(root: Path, paths=None) -> list[Finding]:
    root = root.resolve()
    selected = [(root / path).resolve() for path in paths or ()]
    issues = []
    scanned = 0
    primitives = {}
    callers = defaultdict(set)
    for path in iter_repo_files(root):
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
            source, _, shell = read_source(path, check_text=True)
            snippets = python_heredocs(source) if shell else [(source, 0)]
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
