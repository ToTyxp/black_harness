#!/usr/bin/env python3
"""Enforce four-layer boundaries, script isolation, single-box contract tests and cleanroom rules."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from functools import cache
from pathlib import Path
import re
import sys

if __package__:
    from ._common import (
        Finding, INVALID_RELATIVE_IMPORT, LAYERS, call_aliases, call_name, dynamic_modules, iter_repo_files,
        python_snippets, read_source, resolve_base_import, resolve_import_module, run_repository_gate,
    )
else:
    from _common import (
        Finding, INVALID_RELATIVE_IMPORT, LAYERS, call_aliases, call_name, dynamic_modules, iter_repo_files,
        python_snippets, read_source, resolve_base_import, resolve_import_module, run_repository_gate,
    )


STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__", "typing_extensions"}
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
            base = resolve_base_import(path.parts, node) if isinstance(node, ast.ImportFrom) else ""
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


TEST_LEAF = re.compile(r"tests\.[^.]+\.test_[^.]*")


class _ImportTargets:
    """Expand package members even when the referenced test file is absent."""

    def __contains__(self, module):
        return module == "tests.assembly" or module in RETIRED_MODULES or TEST_LEAF.fullmatch(module) is not None


IMPORT_TARGETS = _ImportTargets()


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

    nodes = tuple(ast.walk(tree))
    aliases = call_aliases(nodes)
    if box_imports is not None:
        box_imports[rel] = list(_box_imports(tree))
    for node in nodes:
        if isinstance(node, ast.Call):
            for module in dynamic_modules(rel.parts, node, call_name(node.func, aliases), IMPORT_TARGETS):
                yield module, offset + node.lineno
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for module, lineno in resolve_import_module(rel.parts, node, IMPORT_TARGETS):
                yield module, offset + lineno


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
    if module == INVALID_RELATIVE_IMPORT:
        return Finding(filename, line, "relative import escapes package root", "use an absolute import within the layer rules")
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


def _is_leaf_check(rel):
    return rel.parent == Path("scripts/checks") and rel.match("check_*.py") and rel.name != "check_fast.py"


def _is_peer(module, rel):
    name = module.lstrip(".").removeprefix("scripts.checks.").removeprefix("checks.").partition(".")[0]
    return name.startswith("check_") and name != rel.stem


def _contract_test_findings(filename, imports):
    boxes = {}
    assembly_line = None
    for line, module in sorted(imports):
        if module == "tests.assembly" or module.startswith("tests.assembly."):
            yield Finding(filename, line, f"tests/contracts/ cannot import {module!r}",
                          "move common fixtures to tests/_support/")
        elif module.startswith("boxes."):
            boxes.setdefault(module.split(".")[1], line)
        elif module == "assembly" or module.startswith("assembly."):
            assembly_line = assembly_line or line
    box_lines = list(boxes.values())
    if len(box_lines) > 1:
        yield Finding(filename, box_lines[1], f"multiple boxes in one contract test: {sorted(boxes)}",
                      "move cross-box tests to tests/assembly/")
    if assembly_line and box_lines:
        yield Finding(filename, max(assembly_line, box_lines[0]), "contract test mixes assembly and box imports",
                      "move integration tests to tests/assembly/")


def _check_imports(python_sources, rel, layer, box_name, siblings, findings, box_imports):
    filename = rel.as_posix()
    leaf_check = _is_leaf_check(rel)
    contract_test = rel.parts[:2] == ("tests", "contracts")
    test_imports = []
    script_boxes = {}
    for source, offset in python_sources:
        for module, line in _python_imports(source, rel, offset, findings, box_imports):
            if any(module == name or module.startswith(name + ".") for name in RETIRED_MODULES):
                findings.append(Finding(
                    filename, line, f"forbidden retired import {module!r}",
                    "remove the import of the retired module",
                ))
            elif TEST_LEAF.match(module):
                findings.append(Finding(filename, line, f"forbidden test leaf import {module!r}",
                                        "move shared fixtures to a non-test support module"))
            elif leaf_check and _is_peer(module, rel):
                findings.append(Finding(filename, line, f"forbidden peer check import {module!r}",
                                        "move shared helpers to scripts/checks/_common.py"))
            elif layer and (issue := _layer_import_finding(filename, line, module, layer, box_name, siblings)):
                findings.append(issue)
            elif contract_test:
                test_imports.append((line, module))
            elif rel.parts[0] == "scripts" and (module == "boxes" or module.startswith("boxes.")):
                # A from-import yields both the package and each requested member.
                script_boxes[line] = module
    for line, module in script_boxes.items():
        findings.append(Finding(filename, line, f"scripts/ cannot import {module!r}",
                                "use assembly entry points or public contracts"))
    if contract_test:
        findings.extend(_contract_test_findings(filename, test_imports))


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
        contents = read_source(path, check_text)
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
        python_sources = python_snippets(source, is_python, is_shell)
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
    for path in iter_repo_files(root):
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
