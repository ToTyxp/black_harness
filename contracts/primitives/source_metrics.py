"""Non-blocking size and complexity advisories for changed production sources."""

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path

from .path_rules import is_metadata_path

_EXCLUDED_DIRS = {"tests", "test", "__tests__", "node_modules", "vendor", "target", "dist", "build",
                  "docs", ".agents", ".."}
_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go", ".mbt", ".sh"}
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


def hotspot_paths(changed_files: Sequence[str]) -> set[Path]:
    return {rel for rel in map(Path, changed_files)
            if not rel.is_absolute() and rel.suffix in _SUFFIXES
            and _EXCLUDED_DIRS.isdisjoint(rel.parts) and ".generated." not in rel.name
            and not is_metadata_path(rel.as_posix())}


def _metrics(rel, source):
    lines = source.count("\n") + int(bool(source) and not source.endswith("\n"))
    cc, function = _peak_function_cc(source) if rel.suffix == ".py" else (0, "")
    return lines, cc, function


def _delta(current, previous):
    return f" [{current - previous:+d}, was {previous}]"


def collect_hotspot_advisories(
    root: Path, changed_files: Sequence[str], *, max_file_lines: int, max_function_cc: int, max_items: int,
    base_sources: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Rank by the larger threshold ratio, breaking ties by repository path."""
    ranked = []
    for rel in hotspot_paths(changed_files):
        path = root / rel
        try:
            if any((root / parent).is_symlink() for parent in reversed(rel.parents[:-1])):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            source = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        lines, cc, function = _metrics(rel, source)
        if lines <= max_file_lines and cc <= max_function_cc:
            continue
        severity = max(lines * max_function_cc, cc * max_file_lines)
        line_delta = cc_delta = ""
        if base_sources is not None:
            previous = base_sources.get(rel.as_posix())
            if previous is None:
                line_delta = " [new]"
            else:
                old_lines, old_cc, _ = _metrics(rel, previous)
                if lines <= max(max_file_lines, old_lines) and cc <= max(max_function_cc, old_cc):
                    continue
                line_delta = _delta(lines, old_lines)
                cc_delta = _delta(cc, old_cc)
        detail = f", max CC={cc}{cc_delta} in {function}" if function else ""
        unit = "line" if lines == 1 else "lines"
        ranked.append((-severity, rel.as_posix(), f"{lines} {unit}{line_delta}{detail}"))
    return tuple(f"{path} ({detail})" for _, path, detail in sorted(ranked)[:max_items])
