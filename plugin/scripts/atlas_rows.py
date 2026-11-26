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
TABLE_CELL = re.compile(r"(?:\\[\\|]|[^|])*")


def _open_no_symlinks(path, flags):
    path = Path(path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)


def _table_cells(line):
    cells = []
    offset = 1
    while offset < len(line):
        match = TABLE_CELL.match(line, offset)
        cell = re.sub(r"\\([\\|])", lambda escape: "|" if escape[1] == "|" else escape[0], match[0])
        cells.append(cell.strip())
        offset = match.end() + 1
    return cells


def _strip_markdown(cell):
    for marker in ("`", "**", "__", "*", "_"):
        if len(cell) > 2 * len(marker) and cell.startswith(marker) and cell.endswith(marker):
            inner = cell[len(marker):-len(marker)]
            if marker == "`":
                return inner.strip() if "`" not in inner else cell
            if not inner.startswith(marker[0]) and not inner.endswith(marker[-1]):
                return _strip_markdown(inner.strip())
    return cell


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse module rows with full descriptions up to the safety limit."""
    if not workspace:
        return []
    modules = []
    fence = ""
    last_module_line = None
    try:
        root = Path(workspace).expanduser().resolve()
        with open(root / ARCHITECTURE, encoding="utf-8", errors="replace", opener=_open_no_symlinks) as atlas:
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

                cells = _table_cells(line)
                if len(cells) not in (4, 5):
                    continue
                if all(ATLAS_SEPARATOR.fullmatch(cell) for cell in cells):
                    # The separator identifies the preceding row as a header.
                    if last_module_line == line_number - 1:
                        modules.pop()
                    continue
                module_id = _strip_markdown(cells[0])
                label = module_id.casefold()
                if not module_id or label in ATLAS_HEADERS or module_id.startswith("示例"):
                    continue
                if "module id" in label or "黑盒模块" in label:
                    continue
                only_does, never_does, flow = cells[-3:]
                modules.append({
                    "module_id": module_id[:64],
                    "status": _strip_markdown(cells[1])[:32] if len(cells) == 5 else "",
                    "only_does": only_does[:ATLAS_RAW_CELL_LIMIT],
                    "never_does": never_does[:ATLAS_RAW_CELL_LIMIT],
                    "flow": flow[:ATLAS_RAW_CELL_LIMIT],
                })
                last_module_line = line_number
    except (OSError, RuntimeError):
        return []
    return modules
