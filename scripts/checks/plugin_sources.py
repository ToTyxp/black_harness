"""Source discovery shared by V10 four-layer production guard gates."""

from pathlib import Path
import argparse
import os

if __package__:
    from .ratchet import Finding, verify_inventory
else:
    from ratchet import Finding, verify_inventory


PRODUCTION_ROOTS = ("vocab", "contracts", "boxes", "assembly")
_SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".sh", ".bash", ".zsh"}
_IGNORED_DIRS = {"__pycache__", "node_modules", "test", "tests", "fixtures", "__tests__"}


def sources(root):
    for top in PRODUCTION_ROOTS:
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


def run_gate(gate_name, scan, argv=None):
    parser = argparse.ArgumentParser(description=f"Check V10 production sources for {gate_name} violations.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--prune", action="store_true")
    args = parser.parse_args(argv)
    baseline = args.baseline or Path("scripts/checks/baselines") / f"{gate_name}.baseline.json"
    discovered = list(sources(args.root))
    if not discovered:
        print(
            Finding(
                ".",
                1,
                "zero production source files discovered under vocab/, contracts/, boxes/, assembly/",
                "restore the V10 four-layer directories before running gates",
            ).format(gate_name)
        )
        return 1
    findings = []
    for path in discovered:
        file = path.relative_to(args.root).as_posix()
        try:
            findings.extend(scan(file, path.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None) or 1
            print(Finding(file, line, f"cannot scan source ({exc})", "repair the source and rerun").format(gate_name))
            return 1
    return verify_inventory(gate_name, args.root / baseline, findings, args.prune)
