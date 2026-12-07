#!/usr/bin/env python3
"""Enforce N02 §2.4 four-layer import boundaries and V10 cleanroom anti-contamination invariants."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
import os
from pathlib import Path
import re
import subprocess
import sys
import tokenize

if __package__:
    from .ratchet import Finding
else:
    from ratchet import Finding


STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__", "typing_extensions"}
LAYERS = ("vocab", "contracts", "boxes", "assembly")
GIT_SKIPPED_DIRS = {".git", ".task-tmp", ".venv", "__pycache__", "node_modules"}
SKIPPED_SOURCE_DIRS = GIT_SKIPPED_DIRS | {"build", "dist", ".worktrees"}
RETIRED_MODULES = frozenset({
    "assembly.steward_cli",
    "boxes.arch_atlas",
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


def _iter_repo_files(root: Path) -> Iterator[Path]:
    if (root / ".git").exists():
        try:
            tracked_and_untracked = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(root),
                 "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                capture_output=True,
                check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            pass
        else:
            paths = {os.fsdecode(name) for name in tracked_and_untracked.split(b"\0") if name}
            for name in sorted(paths):
                rel = Path(name)
                path = root / rel
                if (not GIT_SKIPPED_DIRS.intersection(rel.parts)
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
        if package_depth < 0:
            return [("<invalid-relative-import>", node.lineno)]
        base = rel_parts[:package_depth]
    if node.module:
        base += tuple(node.module.split("."))
    module = ".".join(base)
    results = [(module, node.lineno)]
    for alias in node.names:
        candidate = f"{module}.{alias.name}"
        if alias.name != "*" and (module == "boxes" or candidate in RETIRED_MODULES):
            results.append((candidate, node.lineno))
    return results


def _python_imports(
    source: str, rel: Path, offset: int, findings: list[Finding]
) -> Iterator[tuple[str, int]]:
    filename = rel.as_posix()
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        findings.append(
            Finding(filename, offset + (exc.lineno or 1), f"syntax error: {exc.msg}", "fix Python syntax")
        )
        return

    for node in ast.walk(tree):
        for module, lineno in _resolve_import_module(rel.parts, node):
            yield module, offset + lineno


def scan_repository(root: Path) -> list[Finding]:
    root = root.resolve()
    findings: list[Finding] = []
    py_count = 0

    for layer in LAYERS:
        layer_dir = root / layer
        if not layer_dir.is_dir():
            findings.append(
                Finding(layer, 1, f"missing required layer directory {layer}/", f"create {layer}/")
            )

    for fpath in _iter_repo_files(root):
        rel = fpath.relative_to(root)
        rel_posix = rel.as_posix()
        parts = rel.parts
        layer = parts[0] if len(parts) > 1 else ""
        suffix = fpath.suffix

        if parts[:2] == ("boxes", "conductor") and suffix == ".py":
            findings.append(
                Finding(
                    rel_posix,
                    1,
                    "boxes/conductor must be a 0-line-Python declarative plugin",
                    "move executable logic to boxes/ or assembly/ and keep conductor pure Markdown/JSON",
                )
            )

        is_vendored_asset = layer == "boxes" and "vendor" in parts[2:-1]
        if is_vendored_asset and suffix == ".py":
            findings.append(
                Finding(
                    rel_posix,
                    1,
                    "Python source files are forbidden under boxes/*/vendor/",
                    "keep boxes/*/vendor/ strictly non-Python third-party runtime assets",
                )
            )

        check_layer_imports = layer in LAYERS and suffix == ".py" and not is_vendored_asset
        if check_layer_imports:
            py_count += 1
        check_text = layer in {"vocab", "contracts", "boxes"} and not is_vendored_asset and (
            suffix in CLEANROOM_TEXT_SUFFIXES or (fpath.parent.name == "hooks" and not suffix)
        )
        is_python = suffix == ".py"
        is_shell = suffix == ".sh"
        try:
            if not suffix:
                with fpath.open("rb") as stream:
                    shebang = stream.readline(256)
                is_shell = bool(SHELL_SHEBANG.match(shebang))
                is_python = not is_shell and shebang.startswith(b"#!") and b"python" in shebang
            if is_python:
                with tokenize.open(fpath) as stream:
                    source = stream.read()
            elif is_shell or check_text:
                source = fpath.read_text(encoding="utf-8")
            else:
                continue
        except (OSError, SyntaxError, UnicodeDecodeError, LookupError) as exc:
            findings.append(
                Finding(rel_posix, 1, f"cannot read source: {exc}", "make the file readable with a valid source encoding")
            )
            continue

        if check_text:
            for regex, msg, fix in CONTAMINATION_PATTERNS:
                for match in regex.finditer(source):
                    lineno = source.count("\n", 0, match.start()) + 1
                    findings.append(Finding(rel_posix, lineno, msg, fix))

        if not (is_python or is_shell):
            continue

        box_name = parts[1] if layer == "boxes" and len(parts) >= 3 else ""
        local_siblings: set[str] = set()
        if check_layer_imports and box_name:
            box_root = root / "boxes" / box_name
            for child in box_root.iterdir():
                if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                    local_siblings.add(child.stem)
                elif child.is_dir() and (child / "__init__.py").is_file():
                    local_siblings.add(child.name)
            for child in fpath.parent.iterdir():
                if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                    local_siblings.add(child.stem)

        python_sources = ((source, 0),) if is_python else _python_heredocs(source)
        for python_source, offset in python_sources:
            for mod, lineno in _python_imports(python_source, rel, offset, findings):
                retired_module = ".".join(mod.split(".", 2)[:2])
                if retired_module in RETIRED_MODULES:
                    findings.append(
                        Finding(
                            rel_posix,
                            lineno,
                            f"forbidden retired import {mod!r}",
                            "remove the import of the retired post-hoc module",
                        )
                    )
                    continue

                if not check_layer_imports:
                    continue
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
