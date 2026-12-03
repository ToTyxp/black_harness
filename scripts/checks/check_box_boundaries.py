#!/usr/bin/env python3
"""Enforce N02 §2.4 four-layer import boundaries and V10 cleanroom anti-contamination invariants."""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path
import re
import sys

if __package__:
    from .ratchet import Finding
else:
    from ratchet import Finding


STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__", "typing_extensions"}
LAYERS = ("vocab", "contracts", "boxes", "assembly")
CLEANROOM_TEXT_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".sh", ".md", ".json", ".html", ".css"}
CONTAMINATION_PATTERNS = (
    (
        re.compile(r"--backend\b"),
        "legacy --backend flag is forbidden in V10",
        "remove --backend and route turns through contracts/runner_contract.py",
    ),
    (
        re.compile(r"\.intent\.json\b"),
        "legacy .intent.json sidecar state is forbidden in V10",
        "remove .intent.json references; use native Proceed and merge-main force_ask",
    ),
    (
        re.compile(r"plugins/codex-blackbox\b"),
        "legacy plugins/codex-blackbox path is forbidden inside vocab/, contracts/, and boxes/",
        "target ~/.gemini/config/plugins/bbx-runtime (or bbx-conductor / bbx-observer)",
    ),
)


def _resolve_import_module(rel_parts: tuple[str, ...], node: ast.AST) -> list[tuple[str, int]]:
    results: list[tuple[str, int]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            results.append((alias.name, node.lineno))
    elif isinstance(node, ast.ImportFrom):
        if node.level == 0:
            if node.module:
                results.append((node.module, node.lineno))
        else:
            pkg_parts = list(rel_parts[:-1])
            up = node.level - 1
            if up > len(pkg_parts):
                results.append(("<invalid-relative-import>", node.lineno))
            else:
                base = pkg_parts[: len(pkg_parts) - up]
                if node.module:
                    base.extend(node.module.split("."))
                results.append((".".join(base), node.lineno))
                if len(base) == 1 and base[0] == "boxes":
                    for alias in node.names:
                        if alias.name != "*":
                            results.append((f"boxes.{alias.name}", node.lineno))
        if node.level == 0 and node.module == "boxes":
            for alias in node.names:
                if alias.name != "*":
                    results.append((f"boxes.{alias.name}", node.lineno))
    return results


def scan_repository(root: Path) -> list[Finding]:
    root = root.resolve()
    findings: list[Finding] = []
    py_count = 0

    conductor_dir = root / "boxes" / "conductor"
    if conductor_dir.is_dir():
        for path in sorted(conductor_dir.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            findings.append(
                Finding(
                    rel,
                    1,
                    "boxes/conductor must be a 0-line-Python declarative plugin",
                    "move executable logic to boxes/ or assembly/ and keep conductor pure Markdown/JSON",
                )
            )

    for layer in LAYERS:
        layer_dir = root / layer
        if not layer_dir.is_dir():
            findings.append(
                Finding(layer, 1, f"missing required layer directory {layer}/", f"create {layer}/")
            )
            continue

        for dirpath, dirnames, filenames in os.walk(layer_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in {"__pycache__", "node_modules"} and not d.startswith("."))
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(root)
                rel_posix = rel.as_posix()
                parts = rel.parts

                is_vendored_asset = layer == "boxes" and "vendor" in parts[2:-1]
                if is_vendored_asset and fpath.suffix == ".py":
                    findings.append(
                        Finding(
                            rel_posix,
                            1,
                            "Python source files are forbidden under boxes/*/vendor/",
                            "keep boxes/*/vendor/ strictly non-Python third-party runtime assets",
                        )
                    )
                    continue

                if layer in {"vocab", "contracts", "boxes"} and not is_vendored_asset and (
                    fpath.suffix in CLEANROOM_TEXT_SUFFIXES or (fpath.parent.name == "hooks" and not fpath.suffix)
                ):
                    text = fpath.read_text(encoding="utf-8")
                    for regex, msg, fix in CONTAMINATION_PATTERNS:
                        for match in regex.finditer(text):
                            lineno = text.count("\n", 0, match.start()) + 1
                            findings.append(Finding(rel_posix, lineno, msg, fix))

                if fpath.suffix != ".py":
                    continue
                py_count += 1
                source = fpath.read_text(encoding="utf-8")
                try:
                    tree = ast.parse(source, filename=rel_posix)
                except SyntaxError as exc:
                    findings.append(
                        Finding(rel_posix, exc.lineno or 1, f"syntax error: {exc.msg}", "fix Python syntax")
                    )
                    continue

                box_name = parts[1] if layer == "boxes" and len(parts) >= 3 else ""
                local_siblings: set[str] = set()
                if layer == "boxes" and box_name:
                    box_root = root / "boxes" / box_name
                    for child in box_root.iterdir():
                        if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                            local_siblings.add(child.stem)
                        elif child.is_dir() and (child / "__init__.py").is_file():
                            local_siblings.add(child.name)
                    for child in fpath.parent.iterdir():
                        if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                            local_siblings.add(child.stem)

                for node in ast.walk(tree):
                    if not isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    for mod, lineno in _resolve_import_module(parts, node):
                        if mod == "<invalid-relative-import>":
                            findings.append(
                                Finding(rel_posix, lineno, "relative import escapes package root", "use explicit contract imports")
                            )
                            continue
                        top = mod.split(".", 1)[0]
                        second = mod.split(".")[1] if "." in mod else ""

                        if top in {"plugin", "guards"}:
                            findings.append(
                                Finding(
                                    rel_posix,
                                    lineno,
                                    f"forbidden legacy import {mod!r}",
                                    "import from vocab, contracts, or intra-box modules instead of legacy plugin/guards",
                                )
                            )
                            continue

                        if top == "boxes" and second.startswith("exp_"):
                            if not (layer == "boxes" and box_name == second):
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"experimental cabin {mod!r} must not be imported outside {second}",
                                        "invoke experimental cabins only via standalone subprocess CLI in Stage 3",
                                    )
                                )
                                continue

                        if top == "boxes" and second in {"posthoc_steward", "arch_atlas"}:
                            allowed_steward_importers = {"assembly/steward_cli.py", "assembly/build_release.py"}
                            if not (layer == "boxes" and box_name == second) and rel_posix not in allowed_steward_importers:
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"post-hoc box {mod!r} must stay decoupled from main runtime and other boxes",
                                        f"import boxes.{second} only inside assembly/steward_cli.py or assembly/build_release.py",
                                    )
                                )
                                continue

                        if layer == "vocab":
                            if top not in STDLIB_MODULES and top != "vocab":
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"vocab/ cannot import {mod!r}",
                                        "keep vocab/ strictly pure stdlib + intra-vocab",
                                    )
                                )
                        elif layer == "contracts":
                            if top not in STDLIB_MODULES and top not in {"vocab", "contracts"}:
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"contracts/ cannot import {mod!r}",
                                        "keep contracts/ strictly stdlib + vocab + intra-contracts",
                                    )
                                )
                        elif layer == "boxes":
                            allowed_same_box = top == "boxes" and second == box_name
                            if (
                                top not in STDLIB_MODULES
                                and top not in {"vocab", "contracts"}
                                and not allowed_same_box
                                and top not in local_siblings
                            ):
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"box {box_name!r} cannot import {mod!r}",
                                        f"restrict imports in boxes/{box_name}/ to stdlib, vocab, contracts, and boxes.{box_name}",
                                    )
                                )
                        elif layer == "assembly":
                            if top not in STDLIB_MODULES and top not in {"vocab", "contracts", "boxes", "assembly"}:
                                findings.append(
                                    Finding(
                                        rel_posix,
                                        lineno,
                                        f"assembly/ cannot import {mod!r}",
                                        "restrict assembly/ imports to stdlib, vocab, contracts, boxes (non-exp), and assembly",
                                    )
                                )

    if py_count == 0:
        findings.append(
            Finding(".", 1, "zero Python modules scanned across V10 layers", "populate vocab/ and contracts/")
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args(argv)
    issues = scan_repository(args.root)
    for item in issues:
        print(item.format("box-boundary"))
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
