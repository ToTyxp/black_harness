"""Markdown architecture table rows shared by the Atlas views."""

import os
from pathlib import Path
import re
import stat
import sys
from typing import Dict, List

PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from guards.defaults import ATLAS_RAW_CELL_LIMIT


ARCHITECTURE = Path("ARCHITECTURE.md")
LEGACY_ATLAS = Path("openspec/atlas.md")
ATLAS_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
ATLAS_SEPARATOR = re.compile(r":?-+:?")
ATLAS_HEADERS = {"module", "模块", "模块 id"}
CODE_SUFFIXES = frozenset(".py .sh .js .mjs .cjs .ts .tsx .jsx .go .rs .java .rb .applescript".split())
SCOPE_BRACKETS = {")": "(", "）": "（"}
CODE_SUFFIX = re.compile(r"(?:" + "|".join(map(re.escape, sorted(CODE_SUFFIXES))) + r")(?![\w.-])", re.I)


def _open_no_symlinks(path, flags):
    path = Path(path)
    # Open the parent as well to reject a symlinked openspec directory.
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)


def _open_architecture(root):
    options = {"encoding": "utf-8", "errors": "replace", "opener": _open_no_symlinks}
    try:
        return open(root / ARCHITECTURE, **options)
    except FileNotFoundError:
        return open(root / LEGACY_ATLAS, **options)


def _scope_opening(text):
    expected = [SCOPE_BRACKETS[text[-1]]]
    in_ticks = False
    for index in range(len(text) - 2, -1, -1):
        char = text[index]
        if char == "`":
            in_ticks = not in_ticks
        elif not in_ticks:
            if char in SCOPE_BRACKETS:
                expected.append(SCOPE_BRACKETS[char])
            elif char in SCOPE_BRACKETS.values():
                if char != expected.pop():
                    return None
                if not expected:
                    return index
    return None


def _module_scope(cell):
    text = cell.strip("_* \t")
    if text.endswith(tuple(SCOPE_BRACKETS)):
        opening = _scope_opening(text)
        if opening and text[opening - 1] != "/":
            module_id = text[:opening].strip("`_* \t")
            hint = text[opening + 1:-1]
            if module_id and ("`" in hint or "/" in hint or CODE_SUFFIX.search(hint)):
                return module_id, hint[:ATLAS_RAW_CELL_LIMIT]
    return cell.strip("`_*").strip(), ""


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse module rows with full descriptions up to the safety limit."""
    if not workspace:
        return []
    modules = []
    fence = ""
    last_module_line = None
    try:
        root = Path(workspace).expanduser().resolve()
        with _open_architecture(root) as atlas:
            if not stat.S_ISREG(os.fstat(atlas.fileno()).st_mode):
                return []
            for line_number, raw_line in enumerate(atlas, start=1):
                line = raw_line.strip()
                marker = ATLAS_FENCE.fullmatch(line)
                if fence:
                    if marker and marker[1].startswith(fence) and not marker[2]:
                        fence = ""
                    continue
                if raw_line.startswith(("    ", "\t")):
                    continue
                if marker:
                    fence = marker[1]
                    continue
                if not line.startswith("|"):
                    continue

                cells = [cell.strip() for cell in line[1:].removesuffix("|").split("|")]
                if len(cells) not in (4, 5):
                    continue
                if all(ATLAS_SEPARATOR.fullmatch(cell) for cell in cells):
                    # The separator identifies the preceding row as a header.
                    if last_module_line == line_number - 1:
                        modules.pop()
                    continue
                columns = [cell.strip("`_*").strip() for cell in cells]
                module_id, scope_hint = _module_scope(cells[0])
                label = module_id.casefold()
                if not module_id or label in ATLAS_HEADERS or module_id.startswith("示例"):
                    continue
                if "module id" in label or "黑盒模块" in label:
                    continue
                only_does, never_does, flow = columns[-3:]
                modules.append({
                    "module_id": module_id[:64],
                    "scope_hint": scope_hint,
                    "status": columns[1][:32] if len(columns) == 5 else "",
                    "only_does": only_does[:ATLAS_RAW_CELL_LIMIT],
                    "never_does": never_does[:ATLAS_RAW_CELL_LIMIT],
                    "flow": flow[:ATLAS_RAW_CELL_LIMIT],
                })
                last_module_line = line_number
    except (OSError, RuntimeError):
        return []
    return modules
