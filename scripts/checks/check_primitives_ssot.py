#!/usr/bin/env python3
"""Enforce primitive ownership and restrict stateful operations to designated modules."""

import argparse
import ast
from collections import defaultdict
from pathlib import Path

if __package__:
    from ._common import (
        Finding, LAYERS, UNRESOLVED_IMPORT, call_aliases, call_name, dynamic_import, iter_repo_files,
        python_snippets, read_source, resolve_base_import,
    )
else:
    from _common import (
        Finding, LAYERS, UNRESOLVED_IMPORT, call_aliases, call_name, dynamic_import, iter_repo_files,
        python_snippets, read_source, resolve_base_import,
    )


JSON_OWNER = "contracts/primitives/json_strict.py"
ATOMIC_OWNER = "contracts/primitives/atomic_io.py"
PATH_OWNER = "contracts/primitives/path_rules.py"
ENV_OWNER = "contracts/primitives/runtime_env.py"
ENV_MODULE = ".".join(Path(ENV_OWNER).with_suffix("").parts)
TEXT_OWNER = "contracts/primitives/text_budget.py"
METRICS_OWNER = "contracts/primitives/source_metrics.py"
BATCH_OWNER = "contracts/primitives/batch_edits.py"
_BATCH_DEFINITIONS = {
    "BatchEdit", "ContextRef", "ContextRead", "VALID_BATCH_EDIT_OPS", "batch_edit_item_schema",
    "parse_batch_edits", "validate_batch_edits", "apply_batch_edits", "check_python_syntax_batch",
    "parse_context_ref", "parse_context_reads",
}
_PATH_ALGORITHMS = {
    "compile_scope", "allows_path", "scope_contains", "strict_shrink", "write_scopes_overlap",
    "conflicts_path", "matches_path_globs", "matches_protected_globs", "wildcard", "common_leaf",
    "may_overlap", "within_scope", "is_subscope", "scope_patterns", "is_metadata_path",
}
SCRIPTS = {"scripts/codex-mode.py", "scripts/publish-release.sh"}
# Process creation and session ownership are independent permissions.
_STATEFUL_OWNERS = {
    "Popen": {
        "assembly/bbx_job_host.py", "assembly/bbx_mcp.py", "assembly/build_release.py",
        "boxes/agy_relay/__init__.py", "boxes/codex_runner/transport.py",
        "boxes/worktree_occ/_git.py", "boxes/worktree_occ/_verify.py", "scripts/run_tests_parallel.py",
    },
    "create_subprocess_exec": {"boxes/codex_runner/app_server.py"},
    "create_subprocess_shell": set(),
    "start_new_session": {
        "boxes/agy_relay/__init__.py",
        "boxes/codex_runner/app_server.py",
        "assembly/bbx_job_host.py", "assembly/bbx_mcp.py", "boxes/codex_runner/transport.py",
        "boxes/worktree_occ/_verify.py", "scripts/run_tests_parallel.py",
    },
    "setsid": set(),
    "start_unix_server": {"boxes/codex_runner/daemon.py"},
    "flock": {
        "boxes/codex_runner/_app_hold.py",
        ATOMIC_OWNER, "assembly/build_release.py", "assembly/codex_project.py", "assembly/container.py",
        "boxes/codex_runner/runner.py", "boxes/fact_ledger/storage.py", "scripts/publish-release.sh",
    },
    "TemporaryDirectory": {
        "assembly/build_release.py", "boxes/security_guard/_git_policy.py", "boxes/worktree_occ/_candidate_tree.py",
        "boxes/worktree_occ/_verify.py", "scripts/publish-release.sh",
    },
    "mkdtemp": {"boxes/worktree_occ/_clones.py"},
    "gettempdir": set(),
    "home": {ENV_OWNER},
    "expanduser": {ENV_OWNER, "contracts/cli/_cli_grammar.py", "contracts/cli/_cli_options.py"},
}


def _keyword_arguments(node):
    for keyword in node.keywords:
        if keyword.arg is not None:
            yield keyword.arg, keyword.value, keyword.lineno
        elif isinstance(keyword.value, ast.Dict):
            for key, value in zip(keyword.value.keys, keyword.value.values):
                if isinstance(key, ast.Constant):
                    yield key.value, value, key.lineno


def _stateful_calls(node, aliases):
    name = call_name(node.func, aliases)
    if name == "home" and isinstance(node.func, ast.Attribute):
        receiver = node.func.value
        if call_name(receiver.func if isinstance(receiver, ast.Call) else receiver, aliases) != "Path":
            name = None
    if name in _STATEFUL_OWNERS and name != "start_new_session":
        yield name, node.lineno
    for key, value, line in _keyword_arguments(node):
        if key == "preexec_fn" and call_name(value, aliases) == "setsid":
            yield "setsid", line
        if key == "start_new_session" and isinstance(value, ast.Constant) and value.value is True:
            yield key, line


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
    # NamedTemporaryFile accepts delete as its eighth positional argument.
    values = list(call.args[7:8])
    values.extend(value for key, value, _ in _keyword_arguments(call) if key == "delete")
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
                if module == ENV_MODULE:
                    yield target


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
    if key.startswith(("BBX_", "CODEX_")):
        return f"direct environment read {key}"


def _filters_git_keys(filters, aliases, keys):
    return any(
        isinstance(part, ast.Call) and call_name(part.func, aliases) == "startswith"
        and part.args and any(_env_key(arg, keys) == "GIT_" for arg in ast.walk(part.args[0]))
        for test in filters for part in ast.walk(test)
    )


def _git_cleanup_lines(node, aliases, keys):
    if isinstance(node, ast.For):
        loops = [(node, [stmt.test for stmt in node.body if isinstance(stmt, ast.If)])]
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        loops = ((loop, loop.ifs) for loop in node.generators)
    else:
        return
    for loop, filters in loops:
        if not _filters_git_keys(filters, aliases, keys):
            continue
        # Literal labels can be classified without touching an environment mapping.
        # Inspect the whole expression so an env.pop() in the result stays visible.
        if (isinstance(loop.iter, (ast.List, ast.Tuple, ast.Set))
                and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in loop.iter.elts)
                and not any(_environment(part, aliases) for part in ast.walk(node))):
            continue
        yield loop.target.lineno


def _host_findings(file, nodes, offset, aliases):
    check_env = file != ENV_OWNER and (file.startswith("scripts/") or file.partition("/")[0] in LAYERS)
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
        if check_env:
            if violation := _environment_violation(node, aliases, keys):
                yield Finding(file, offset + node.lineno, violation, f"use {ENV_OWNER}")
            for line in _git_cleanup_lines(node, aliases, keys):
                yield Finding(file, offset + line, "private Git environment cleanup", f"use {ENV_OWNER}")
        if isinstance(node, ast.Call):
            for operation, line in _stateful_calls(node, aliases):
                if file not in _STATEFUL_OWNERS[operation]:
                    fix = f"use {ENV_OWNER}" if operation in {"home", "expanduser"} else "use the owning module"
                    label = "Path.home" if operation == "home" else operation
                    yield Finding(file, offset + line, f"forbidden stateful operation {label}", fix)


def _runtime_findings(file, nodes, offset, aliases):
    for node in nodes:
        if file != BATCH_OWNER:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = node.name
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                name = node.id
            else:
                name = ""
            if name.lstrip("_") in _BATCH_DEFINITIONS:
                yield Finding(file, offset + node.lineno, f"duplicate batch primitive {name}", f"use {BATCH_OWNER}")
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules = [node.module]
            if node.module in {"glob", "pathlib"} and any(alias.name == "fnmatch" for alias in node.names):
                modules.append("fnmatch")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if file != ENV_OWNER and node.name.lstrip("_") == "resolve_canonical_path":
                yield Finding(file, offset + node.lineno, f"duplicate path algorithm {node.name}", f"use {ENV_OWNER}")
            if file != TEXT_OWNER and node.name.lstrip("_") in {"clip_utf8", "clip_utf8_edges"}:
                yield Finding(file, offset + node.lineno, f"duplicate text budget {node.name}", f"use {TEXT_OWNER}")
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


def findings(file, source, offset=0, *, callers=None, report=True, primitives=None):
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError as exc:
        if report:
            yield Finding(file, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        return
    nodes = tuple(ast.walk(tree))
    if callers is not None:
        rel = Path(file)
        for name in _called_primitives(nodes, rel):
            callers[name].add(_caller(rel))
    if not report:
        return
    if file == ENV_OWNER and primitives is not None:
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and (
                node.name.startswith(("expand_host_", "resolve_")) and node.name != "resolve_loopback_proxy"
                or node.name == "runtime_dirs"
            ):
                primitives[f"{ENV_MODULE}.{node.name}"] = (file, node.lineno)
    aliases = call_aliases(nodes, (*_STATEFUL_OWNERS, "Path", "mkstemp", "NamedTemporaryFile", "truncate", "normalize",
                                   "getenv", "getenvb", "environ", "environb"))
    yield from _host_findings(file, nodes, offset, aliases)
    # Offline tools share host and resource rules, but are not runtime primitive consumers.
    if not file.startswith("scripts/") or file in SCRIPTS:
        yield from _runtime_findings(file, nodes, offset, aliases)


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
        report = (any(path.is_relative_to(base) for base in selected) if selected
                  else production or rel.parts[0] == "scripts")
        if not report and not production:
            continue
        if path.suffix not in {"", ".py", ".sh"}:
            continue
        primitive = rel.parts[:2] == ("contracts", "primitives")
        if report and primitive and path.suffix == ".py" and path.name != "__init__.py":
            primitives[".".join(rel.with_suffix("").parts)] = (file, 1)
        try:
            contents = read_source(path, check_text=False)
            if contents is None:
                continue
            for snippet, offset in python_snippets(*contents):
                scanned += int(report)
                issues.extend(findings(file, snippet, offset, report=report, primitives=primitives,
                                       callers=callers if production and not primitive else None))
        except (OSError, SyntaxError, ValueError, LookupError) as exc:
            if report:
                issues.append(Finding(file, 1, f"cannot scan source: {exc}", "repair source encoding"))
    for name, (file, line) in primitives.items():
        if len(callers[name]) < 2:
            issues.append(Finding(file, line, f"{name} requires at least two independent production callers",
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
