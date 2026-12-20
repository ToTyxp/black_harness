"""Non-blocking size and complexity advisories for changed production sources."""

import ast
from collections.abc import Sequence
from pathlib import Path


_ROOTS = {"vocab", "contracts", "boxes", "assembly", "scripts"}
_SUFFIXES = {".py", ".js", ".mjs", ".sh"}
_DECISIONS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)


def _peak_function_cc(source: str) -> tuple[int, str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, SyntaxWarning, ValueError, RecursionError, OverflowError):
        # Line counts remain available even when this interpreter cannot parse the file.
        return 0, ""

    peak, name = 0, ""
    scopes = [("", tree.body)]
    while scopes:
        function, body = scopes.pop()
        cc = 1
        pending = list(body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append((node.name, node.body))
                continue
            if isinstance(node, _DECISIONS):
                cc += 1
            elif isinstance(node, ast.BoolOp):
                cc += len(node.values) - 1
            pending.extend(ast.iter_child_nodes(node))
        if function and cc > peak:
            peak, name = cc, function
    return peak, name


def collect_hotspot_advisories(
    root: Path, changed_files: Sequence[str], *, max_file_lines: int, max_function_cc: int, max_items: int,
) -> tuple[str, ...]:
    """Rank by the larger threshold ratio, breaking ties by repository path."""
    ranked = []
    for rel in set(map(Path, changed_files)):
        if (len(rel.parts) < 2 or rel.parts[0] not in _ROOTS or rel.suffix not in _SUFFIXES
                or ".." in rel.parts or "tests" in rel.parts or ".generated." in rel.name):
            continue
        path = root / rel
        try:
            if any((root / parent).is_symlink() for parent in reversed(rel.parents[:-1])):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            source = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        lines = source.count("\n") + int(bool(source) and not source.endswith("\n"))
        cc, function = _peak_function_cc(source) if rel.suffix == ".py" else (0, "")
        if lines <= max_file_lines and cc <= max_function_cc:
            continue
        severity = max(lines * max_function_cc, cc * max_file_lines)
        detail = f", max CC={cc} in {function}" if function else ""
        unit = "line" if lines == 1 else "lines"
        ranked.append((-severity, rel.as_posix(), f"{lines} {unit}{detail}"))
    return tuple(f"{path} ({detail})" for _, path, detail in sorted(ranked)[:max_items])
