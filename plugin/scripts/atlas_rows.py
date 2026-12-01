"""Architecture document selection and Markdown rows shared by the Atlas views."""

from contextlib import contextmanager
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


ARCHITECTURE = Path("docs/architecture.md")
LEGACY_ARCHITECTURE = Path("ARCHITECTURE.md")
LEGACY_ATLAS = Path("openspec/atlas.md")
ATLAS_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
ATLAS_SEPARATOR = re.compile(r":?-+:?")
ATLAS_HEADERS = {"module", "模块", "模块 id"}
TABLE_CELL = re.compile(r"(?:\\[\\|]|[^|])*")


def _open_no_symlinks(path, flags):
    path = Path(path)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory_flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)


@contextmanager
def _open_document(path):
    with open(path, encoding="utf-8", errors="replace", opener=_open_no_symlinks) as atlas:
        metadata = os.fstat(atlas.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("Atlas input must be a regular file")
        yield atlas, metadata


def architecture_mtime(path):
    """Return the modification time of a safely readable architecture document."""
    try:
        with _open_document(path) as (_, metadata):
            return metadata.st_mtime_ns
    except FileNotFoundError:
        return None
    except OSError:
        return "unavailable"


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


def _parse_rows(atlas):
    modules = []
    fence = ""
    last_module_line = None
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
    return modules


def _read_document(path, *, read_rows=True):
    try:
        with _open_document(path) as (atlas, metadata):
            if metadata.st_size == 0:
                return [], "empty"
            try:
                rows = _parse_rows(atlas) if read_rows else []
            except OSError:
                return [], "unavailable"
            return rows, "present"
    except FileNotFoundError:
        return [], "missing"
    except OSError:
        return [], "unavailable"


def read_architecture(root, *, diagnose=False):
    """Read the selected rows and optionally check the unused legacy paths."""
    status = dict.fromkeys((ARCHITECTURE, LEGACY_ARCHITECTURE, LEGACY_ATLAS), "missing")
    if root is None:
        return [], status
    rows, status[ARCHITECTURE] = _read_document(root / ARCHITECTURE)
    if status[ARCHITECTURE] == "missing":
        rows, status[LEGACY_ARCHITECTURE] = _read_document(root / LEGACY_ARCHITECTURE)
    elif diagnose:
        _, status[LEGACY_ARCHITECTURE] = _read_document(root / LEGACY_ARCHITECTURE, read_rows=False)
    if diagnose:
        _, status[LEGACY_ATLAS] = _read_document(root / LEGACY_ATLAS, read_rows=False)
    return rows, status


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse module rows with full descriptions up to the safety limit."""
    if not workspace:
        return []
    try:
        root = Path(workspace).expanduser().resolve()
    except (OSError, RuntimeError):
        return []
    rows, _ = read_architecture(root)
    return rows
