"""Check test suite ownership, file sizes and OCC/Lease class sizes."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from scripts.checks._common import Finding, resolve_base_import, run_repository_gate
from scripts.checks.test_suites import load_suites


_ROOTS = frozenset({
    "tests._support.lease.LeaseKernelBase",
    "tests.contracts._occ_test_base.OccTestBase",
})
_CONTRACTS = Path("tests/contracts")


@dataclass(frozen=True)
class _Class:
    path: Path
    line: int
    bases: tuple[str, ...]
    methods: dict[str, int]


def _base_name(expr, module, bindings):
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value, module, bindings)
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id, f"{module}.{expr.id}")
    if isinstance(expr, ast.Attribute):
        parent = _base_name(expr.value, module, bindings)
        if parent:
            return f"{parent}.{expr.attr}"
    return None


def _index_module(rel, tree, classes, exports):
    parts = rel.with_suffix("").parts
    module = ".".join(parts[:-1] if rel.name == "__init__.py" else parts)
    bindings = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                bindings[alias.asname or head] = alias.name if alias.asname else head
        elif isinstance(node, ast.ImportFrom):
            source = resolve_base_import(rel.parts, node)
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{source}.{alias.name}"
        elif isinstance(node, ast.ClassDef):
            bases = tuple(name for base in node.bases
                          if (name := _base_name(base, module, bindings)))
            methods = {
                item.name: item.lineno for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name.startswith("test_")
            }
            qualified = f"{module}.{node.name}"
            classes[qualified] = _Class(rel, node.lineno, bases, methods)
            bindings[node.name] = qualified
    for local, target in bindings.items():
        qualified = f"{module}.{local}"
        if qualified != target:
            exports[qualified] = target


def _ancestry(name, classes, exports):
    # Traverse every mixin as well as the OCC/Lease branch. A diamond or an
    # override contributes each discoverable method name only once.
    pending = [name]
    seen = set()
    methods = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if current in classes:
            info = classes[current]
            methods.update(info.methods)
            pending.extend(info.bases)
        elif current in exports:
            pending.append(exports[current])
    return bool(seen & _ROOTS), methods


def _class_findings(classes, exports, limit):
    for name, info in sorted(classes.items()):
        if _CONTRACTS not in info.path.parents:
            continue
        file = info.path.as_posix()
        if info.path.name.startswith("_"):
            for method, line in info.methods.items():
                yield Finding(file, line, f"shared base defines {name}.{method}",
                              "Move test_* methods to a test module.")
        elif info.path.name.startswith("test_"):
            managed, methods = _ancestry(name, classes, exports)
            if managed and len(methods) > limit:
                yield Finding(file, info.line,
                              f"OCC/Lease class {name} has {len(methods)} tests, max_occ_class_tests={limit}",
                              "Split the class and keep shared helpers free of tests.")


def scan(root: Path) -> list[Finding]:
    try:
        config = load_suites(root)
    except (OSError, ValueError) as exc:
        return [Finding("tests/suites.json", 1, str(exc),
                        "Fix the suite index and assign each discovered test to exactly one suite.")]

    root = config.root
    limit = config.limits.max_file_bytes
    issues = []
    classes = {}
    exports = {}
    sources = sorted((root / "tests").rglob("*.py"))
    sources.extend(sorted((root / "bbx-observer/tests").glob("*.test.mjs")))
    for path in sources:
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        try:
            size = path.stat().st_size
            if size > limit:
                issues.append(Finding(rel.as_posix(), 1,
                                      f"{size} bytes exceeds max_file_bytes={limit} by {size - limit} bytes",
                                      "Split the test file or its shared helpers."))
                continue
            if rel.parts[:2] in (("tests", "contracts"), ("tests", "_support")):
                tree = ast.parse(path.read_bytes(), filename=rel.as_posix())
                _index_module(rel, tree, classes, exports)
        except (OSError, SyntaxError, ValueError) as exc:
            issues.append(Finding(rel.as_posix(), getattr(exc, "lineno", None) or 1,
                                  str(exc), "Ensure the test source is readable and valid."))
    issues.extend(_class_findings(classes, exports, config.limits.max_occ_class_tests))
    return issues


def main(argv=None):
    return run_repository_gate("test-suites", __doc__, scan, argv)


if __name__ == "__main__":
    raise SystemExit(main())
