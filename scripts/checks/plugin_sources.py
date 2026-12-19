"""Source discovery shared by V10 four-layer production guard gates."""

from pathlib import Path
import os

if __package__:
    from ._common import Finding, LAYERS, run_repository_gate
else:
    from _common import Finding, LAYERS, run_repository_gate


_SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".sh", ".bash", ".zsh"}
_IGNORED_DIRS = {"__pycache__", "node_modules", "test", "tests", "fixtures", "__tests__"}


def sources(root):
    for top in LAYERS:
        base = root / top
        if base.is_symlink() or not base.is_dir():
            continue
        for directory, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS and not d.startswith("."))
            for name in sorted(names):
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    continue
                if path.suffix in _SOURCE_SUFFIXES or (path.parent.name == "hooks" and not path.suffix):
                    yield path


def scan_sources(root, scan):
    discovered = list(sources(root))
    if not discovered:
        return [Finding(".", 1, "zero production source files discovered under vocab/, contracts/, boxes/, assembly/",
                        "restore the V10 four-layer directories before running gates")]
    findings = []
    for path in discovered:
        file = path.relative_to(root).as_posix()
        try:
            findings.extend(scan(file, path.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None) or 1
            findings.append(Finding(file, line, f"cannot scan source ({exc})", "repair the source and rerun"))
    return sorted(findings, key=lambda item: (item.file, item.line, item.invariant))


def run_gate(gate_name, scan, argv=None):
    return run_repository_gate(gate_name, f"Check V10 production sources for {gate_name} violations.",
                               lambda root: scan_sources(root, scan), argv)
