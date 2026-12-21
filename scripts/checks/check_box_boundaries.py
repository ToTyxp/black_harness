#!/usr/bin/env python3
"""Enforce N02 §2.4 four-layer import boundaries and V10 cleanroom anti-contamination invariants."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from functools import cache
import os
from pathlib import Path
import re
import sys
import tokenize

if __package__:
    from ._common import BASE_IGNORED_DIRS, Finding, LAYERS, nul_paths, run_git, run_repository_gate
else:
    from _common import BASE_IGNORED_DIRS, Finding, LAYERS, nul_paths, run_git, run_repository_gate


STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__", "typing_extensions"}
SKIPPED_SOURCE_DIRS = BASE_IGNORED_DIRS | {"build", "dist", ".worktrees"}
CONTRACT_LEVELS = ("primitives", "policies", "ports", "cli")
LAYER_IMPORTS = {
    "vocab": {"vocab"},
    "contracts": {"vocab", "contracts"},
    "boxes": {"vocab", "contracts"},
    "assembly": set(LAYERS),
}
LAYER_IMPORT_FIXES = {
    "vocab": "keep vocab/ strictly pure stdlib + intra-vocab",
    "contracts": "keep contracts/ strictly stdlib + vocab + intra-contracts",
    "assembly": "restrict assembly/ imports to stdlib, vocab, contracts, boxes, and assembly",
}
RETIRED_MODULES = frozenset({
    "assembly.steward_cli",
    "boxes.arch_atlas",
    "boxes.observer_ui",
    "contracts.ports.observer_contract",
    "boxes.posthoc_steward",
    "contracts.atlas_contract",
})
CLEANROOM_TEXT_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".sh", ".md", ".json", ".html", ".css"}
SHELL_SHEBANG = re.compile(rb"^#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-S[ \t]+)?)?[a-z]*sh(?:\s|$)")
HEREDOC_OP = re.compile(r"<<(?P<strip_tabs>-?)[ \t]*(?P<quote>['\"]?)(?P<delimiter>[\w.-]+)(?P=quote)(?=[ \t;&|()<>]|$)")
PYTHON_CMD_SEGMENT = re.compile(
    r"""
    ^[ \t]*
    (?:(?:[A-Za-z_]\w*=(?:'[^']*'|"[^"\\]*(?:\\.[^"\\]*)*"|[^\s]*)[ \t]+)|exec[ \t]+)*
    (?:[^\s'"<>;&|()#]+/)?python3?(?=[ \t<]|$)
    """,
    re.VERBOSE,
)
CONTAMINATION_PATTERNS = (
    (
        re.compile(r"--backend\b"),
        "legacy --backend flag is forbidden in V10",
        "remove --backend and route turns through contracts/ports/runner_contract.py",
    ),
    (
        re.compile(r"\.intent\.json\b"),
        "legacy .intent.json sidecar state is forbidden in V10",
        "remove .intent.json references; use native Proceed and merge-main force_ask",
    ),
    (
        re.compile(r"plugins/codex-blackbox\b"),
        "legacy plugins/codex-blackbox path is forbidden inside vocab/, contracts/, and boxes/",
        "target ~/.gemini/config/plugins/bbx-runtime (or bbx-conductor)",
    ),
)


def _iter_repo_files(root: Path) -> Iterator[Path]:
    if (root / ".git").exists():
        try:
            tracked_and_untracked = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        except (OSError, ValueError):
            pass
        else:
            paths = set(nul_paths(tracked_and_untracked))
            for name in sorted(paths):
                rel = Path(name)
                path = root / rel
                if (not BASE_IGNORED_DIRS.intersection(rel.parts)
                        and not path.is_symlink()
                        and path.is_file()
                        and not any((root / parent).is_symlink() for parent in rel.parents)):
                    yield path
            return

    walked_files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIPPED_SOURCE_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if name not in SKIPPED_SOURCE_DIRS and not path.is_symlink() and path.is_file():
                walked_files.append(path)
    yield from sorted(walked_files, key=Path.as_posix)


def _heredocs_on_line(line: str) -> list[tuple[str, bool, bool]]:
    heredocs: list[tuple[str, bool, bool]] = []
    quote = ""
    escaped = False
    cmd_start = 0
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = ""
            index += 1
            continue
        if ch == "\\":
            escaped = True
            index += 1
            continue
        if quote == '"':
            if ch == '"':
                quote = ""
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            index += 1
            continue
        if ch == "#" and (index == 0 or line[index - 1] in " \t;|&("):
            break
        if ch in ";|&(":
            cmd_start = index + 1
            index += 1
            continue
        if ch == "<" and line.startswith("<<", index):
            if line.startswith("<<<", index):
                index += 3
                continue
            match = HEREDOC_OP.match(line, index)
            if match:
                segment = line[cmd_start:index]
                heredocs.append((match["delimiter"], bool(match["strip_tabs"]), bool(PYTHON_CMD_SEGMENT.match(segment))))
                index = match.end()
                continue
        index += 1
    return heredocs


def _has_line_continuation(line: str) -> bool:
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def _python_heredocs(source: str) -> Iterator[tuple[str, int]]:
    lines = iter(enumerate(source.split("\n"), start=1))
    for lineno, line in lines:
        parts = [line]
        last_lineno = lineno
        while _has_line_continuation(parts[-1]):
            parts[-1] = parts[-1][:-1]
            try:
                last_lineno, next_line = next(lines)
            except StopIteration:
                break
            parts.append(next_line)
        logical = "".join(parts)
        heredocs = _heredocs_on_line(logical)
        if not heredocs:
            continue
        cursor = last_lineno
        for delimiter, strip_tabs, is_python in heredocs:
            body_offset = cursor
            body: list[str] = []
            for body_lineno, body_line in lines:
                cursor = body_lineno
                if strip_tabs:
                    body_line = body_line.lstrip("\t")
                if body_line == delimiter:
                    break
                body.append(body_line)
            if is_python:
                yield "\n".join(body), body_offset


def _resolve_import_module(rel_parts: tuple[str, ...], node: ast.AST) -> list[tuple[str, int]]:
    if isinstance(node, ast.Import):
        return [(alias.name, node.lineno) for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []

    base: tuple[str, ...] = ()
    if node.level:
        package_depth = len(rel_parts) - node.level
        if package_depth < 0 or (package_depth == 0 and rel_parts[:2] == ("contracts", "primitives")):
            return [("<invalid-relative-import>", node.lineno)]
        base = rel_parts[:package_depth]
    if node.module:
        base += tuple(node.module.split("."))
    names = [alias.name for alias in node.names]
    return [(target, node.lineno) for target in _from_modules(rel_parts, ".".join(base), names)]


def _from_modules(rel_parts, module, names):
    if names and rel_parts[0] == "contracts" and len(rel_parts) > 2 and module == "contracts":
        for name in names:
            yield f"contracts.{name}"
        return
    yield module
    for name in names:
        candidate = f"{module}.{name}"
        if name != "*" and (module == "boxes" or candidate in RETIRED_MODULES):
            yield candidate


UNRESOLVED_IMPORT = "<unresolved dynamic import>"


def _call_name(expr, aliases):
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "getattr"
            and len(expr.args) >= 2 and isinstance(expr.args[1], ast.Constant)
            and isinstance(expr.args[1].value, str)):
        return expr.args[1].value
    return None


def _call_aliases(tree, extra_names=()):
    names = {"__import__", "import_module", *extra_names}
    aliases = {
        name.asname: name.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for name in node.names if name.asname and name.name in names
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and (name := _call_name(node.value, aliases)) in names:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = name
    return aliases


def _dynamic_import(call, name):
    if name not in ("__import__", "import_module"):
        return None
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return UNRESOLVED_IMPORT


def _dynamic_modules(rel_parts, call, name):
    module = _dynamic_import(call, name)
    if module is None:
        return
    if name != "__import__" or module == UNRESOLVED_IMPORT:
        yield module
        return
    if any(isinstance(arg, ast.Starred) for arg in call.args[:4]) or any(k.arg is None for k in call.keywords):
        yield UNRESOLVED_IMPORT
        return
    fromlist = call.args[3] if len(call.args) > 3 else next(
        (k.value for k in call.keywords if k.arg == "fromlist"), None
    )
    if fromlist is None or (isinstance(fromlist, ast.Constant) and fromlist.value is None):
        yield module
        return
    if not isinstance(fromlist, (ast.List, ast.Tuple)):
        yield UNRESOLVED_IMPORT
        return
    names = []
    for item in fromlist.elts:
        if isinstance(item, ast.Constant) and isinstance(item.value, str) and item.value != "*":
            names.append(item.value)
        else:
            yield UNRESOLVED_IMPORT
    yield from _from_modules(rel_parts, module, names)


def _box_imports(node, local=False):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node, local
        return
    local = local or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from _box_imports(child, local)


def _components(graph):
    """Tarjan components over resolved module edges."""
    indices, low, stack, active = {}, {}, [], set()

    def visit(module):
        indices[module] = low[module] = len(indices)
        stack.append(module)
        active.add(module)
        for target in graph[module]:
            if target not in indices:
                yield from visit(target)
                low[module] = min(low[module], low[target])
            elif target in active:
                low[module] = min(low[module], indices[target])
        if low[module] == indices[module]:
            component = set()
            while module not in component:
                member = stack.pop()
                active.remove(member)
                component.add(member)
            yield component

    for module in graph:
        if module not in indices:
            yield from visit(module)


def _box_findings(imports):
    files = {".".join(path.with_suffix("").parts).removesuffix(".__init__"): path for path in imports}
    graph = {module: {} for module in files}
    for module, path in files.items():
        box = ".".join(path.parts[:2])
        for node, local in imports[path]:
            base = _resolve_import_module(path.parts, node)[0][0] if isinstance(node, ast.ImportFrom) else ""
            for alias in node.names:
                target = base or alias.name
                top = target.partition(".")[0]
                if top not in STDLIB_MODULES and top not in LAYERS:
                    for parent in (path.parent, Path(*path.parts[:2])):
                        candidate = ".".join((*parent.parts, target))
                        if candidate in files:
                            target = candidate
                            break
                # Prefer the actual child module over the package initializer.
                if base and f"{target}.{alias.name}" in files:
                    target = f"{target}.{alias.name}"
                if target not in files or not (target == box or target.startswith(box + ".")):
                    continue
                graph[module][target] = node.lineno
                if local:
                    yield Finding(path.as_posix(), node.lineno, f"delayed intra-box import {target!r}",
                                  "move the import to module scope")
    for component in _components(graph):
        first = min(component)
        if len(component) > 1 or first in graph[first]:
            line = min(line for target, line in graph[first].items() if target in component)
            yield Finding(files[first].as_posix(), line, f"intra-box import cycle: {sorted(component)}",
                          "break the module dependency cycle")


def _python_imports(
    source: str, rel: Path, offset: int, findings: list[Finding], box_imports
) -> Iterator[tuple[str, int]]:
    filename = rel.as_posix()
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        findings.append(
            Finding(filename, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        )
        return

    if rel.parts[0] in LAYERS:
        aliases = _call_aliases(tree)
        for call in ast.walk(tree):
            if isinstance(call, ast.Call):
                for module in _dynamic_modules(rel.parts, call, _call_name(call.func, aliases)):
                    yield module, offset + call.lineno
    nodes = ast.walk(tree)
    if box_imports is not None:
        box_imports[rel] = list(_box_imports(tree))
        nodes = (node for node, _ in box_imports[rel])
    for node in nodes:
        for module, lineno in _resolve_import_module(rel.parts, node):
            yield module, offset + lineno


def _read_source(path, check_text):
    is_python = path.suffix == ".py"
    is_shell = path.suffix == ".sh"
    if not path.suffix:
        with path.open("rb") as stream:
            shebang = stream.readline(256)
        is_shell = bool(SHELL_SHEBANG.match(shebang))
        is_python = not is_shell and shebang.startswith(b"#!") and b"python" in shebang
    if is_python:
        with tokenize.open(path) as stream:
            return stream.read(), is_python, is_shell
    if is_shell or check_text:
        return path.read_text(encoding="utf-8"), is_python, is_shell
    return None


def _text_findings(filename, source):
    for regex, message, fix in CONTAMINATION_PATTERNS:
        for match in regex.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            yield Finding(filename, line, message, fix)


def _sibling_modules(directory, *, packages):
    modules = set()
    for child in directory.iterdir():
        if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
            modules.add(child.stem)
        elif packages and child.is_dir() and (child / "__init__.py").is_file():
            modules.add(child.name)
    return frozenset(modules)


def _layer_import_finding(filename, line, module, layer, box_name, siblings):
    if module == "<invalid-relative-import>":
        return Finding(filename, line, "relative import escapes package root", "use explicit contract imports")
    top, _, rest = module.partition(".")
    if filename.startswith("contracts/primitives/"):
        if top in sys.stdlib_module_names or top == "vocab" or module.split(".")[:2] == ["contracts", "primitives"]:
            return None
        return Finding(
            filename, line, f"contracts/primitives/ cannot import {module!r}",
            "restrict primitives to stdlib, vocab and contracts.primitives",
        )
    if layer == "contracts" and top == "contracts":
        owner = filename.split("/")[1]
        target = rest.partition(".")[0]
        if owner in CONTRACT_LEVELS and target in CONTRACT_LEVELS and (
                CONTRACT_LEVELS.index(target) > CONTRACT_LEVELS.index(owner)):
            return Finding(filename, line, f"contracts/{owner}/ cannot import {module!r}",
                           "import only from the same or a lower contract level")
    if top in {"plugin", "guards"}:
        return Finding(
            filename, line, f"forbidden legacy import {module!r}",
            "import from vocab, contracts, or intra-box modules instead of legacy plugin/guards",
        )
    if top in STDLIB_MODULES or top in LAYER_IMPORTS[layer]:
        return None
    if layer == "boxes":
        if (top == "boxes" and rest.partition(".")[0] == box_name) or top in siblings:
            return None
        return Finding(
            filename, line, f"box {box_name!r} cannot import {module!r}",
            f"restrict imports in boxes/{box_name}/ to stdlib, vocab, contracts, and boxes.{box_name}",
        )
    return Finding(filename, line, f"{layer}/ cannot import {module!r}", LAYER_IMPORT_FIXES[layer])


def _check_imports(python_sources, rel, layer, box_name, siblings, findings, box_imports):
    filename = rel.as_posix()
    for source, offset in python_sources:
        for module, line in _python_imports(source, rel, offset, findings, box_imports):
            if any(module == name or module.startswith(name + ".") for name in RETIRED_MODULES):
                findings.append(Finding(
                    filename, line, f"forbidden retired import {module!r}",
                    "remove the import of the retired module",
                ))
            elif layer and (issue := _layer_import_finding(filename, line, module, layer, box_name, siblings)):
                findings.append(issue)


def _scan_file(root, path, sibling_modules, findings, box_imports):
    rel = path.relative_to(root)
    filename = rel.as_posix()
    parts = rel.parts
    layer = parts[0] if len(parts) > 1 else ""
    suffix = path.suffix
    vendored = layer == "boxes" and "vendor" in parts[2:-1]

    if layer == "contracts" and filename != "contracts/__init__.py" and (
            len(parts) == 2 or parts[1] not in CONTRACT_LEVELS):
        findings.append(Finding(
            filename, 1, "contracts/ allows only __init__.py and the standard contract packages",
            f"move the file under contracts/ into one of: {', '.join(CONTRACT_LEVELS)}",
        ))
    if suffix == ".py" and parts[:2] == ("boxes", "conductor"):
        findings.append(Finding(
            filename, 1, "boxes/conductor must be a 0-line-Python declarative plugin",
            "move executable logic to boxes/ or assembly/ and keep conductor pure Markdown/JSON",
        ))
    if suffix == ".py" and vendored:
        findings.append(Finding(
            filename, 1, "Python source files are forbidden under boxes/*/vendor/",
            "keep boxes/*/vendor/ strictly non-Python third-party runtime assets",
        ))

    check_text = layer in {"vocab", "contracts", "boxes"} and not vendored and (
        suffix in CLEANROOM_TEXT_SUFFIXES or (path.parent.name == "hooks" and not suffix)
    )
    try:
        contents = _read_source(path, check_text)
    except (OSError, SyntaxError, UnicodeDecodeError, LookupError) as exc:
        findings.append(Finding(
            filename, 1, f"cannot read source: {exc}", "make the file readable with a valid source encoding",
        ))
        return False
    if contents is None:
        return False

    source, is_python, is_shell = contents
    check_layer_imports = layer in LAYERS and not vendored
    is_layer_module = check_layer_imports and is_python
    if check_text:
        findings.extend(_text_findings(filename, source))
    if is_python or is_shell:
        box_name = parts[1] if layer == "boxes" and len(parts) >= 3 else ""
        siblings = frozenset()
        if check_layer_imports and box_name:
            box_root = root / "boxes" / box_name
            siblings = sibling_modules(box_root, packages=True)
            if path.parent != box_root:
                siblings |= sibling_modules(path.parent, packages=False)
        python_sources = ((source, 0),) if is_python else _python_heredocs(source)
        _check_imports(python_sources, rel, layer if check_layer_imports else "", box_name, siblings, findings,
                       box_imports if is_layer_module and box_name else None)
    return is_layer_module


def scan_repository(root: Path) -> list[Finding]:
    root = root.resolve()
    findings = [
        Finding(layer, 1, f"missing required layer directory {layer}/", f"create {layer}/")
        for layer in LAYERS if not (root / layer).is_dir()
    ]
    sibling_modules = cache(_sibling_modules)
    box_imports = {}
    py_count = 0
    for path in _iter_repo_files(root):
        py_count += _scan_file(root, path, sibling_modules, findings, box_imports)
    findings.extend(_box_findings(box_imports))
    if py_count == 0:
        findings.append(
            Finding(".", 1, "zero Python modules scanned across V10 layers", "populate vocab/ and contracts/")
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    return run_repository_gate("box-boundary", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
