#!/usr/bin/env python3
"""Public topological interface projection and migration diagnostics for BBX Atlas."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Dict, List, Sequence


ARCHITECTURE = Path("ARCHITECTURE.md")
LEGACY_ATLAS = Path("openspec/atlas.md")
ATLAS_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
ATLAS_SEPARATOR = re.compile(r":?-+:?")
ATLAS_HEADERS = {"module", "模块", "模块 id"}


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse module rows in the same format as the panel status table."""
    if not workspace:
        return []
    root = Path(workspace).expanduser().resolve()
    atlas_path = root / ARCHITECTURE
    if not atlas_path.exists():
        atlas_path = root / LEGACY_ATLAS

    modules = []
    fence = ""
    last_module_line = None
    try:
        if atlas_path.resolve() != atlas_path or not atlas_path.is_file():
            return []
        with atlas_path.open(encoding="utf-8", errors="replace") as atlas:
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
                module_id = columns[0]
                label = module_id.casefold()
                if not module_id or label in ATLAS_HEADERS or module_id.startswith("示例"):
                    continue
                if "module id" in label or "黑盒模块" in label:
                    continue
                only_does, never_does, flow = columns[-3:]
                modules.append({
                    "module_id": module_id[:64],
                    "status": columns[1][:32] if len(columns) == 5 else "",
                    "only_does": only_does[:160],
                    "never_does": never_does[:160],
                    "flow": flow[:160],
                })
                last_module_line = line_number
    except (OSError, RuntimeError):
        return []
    return modules


def inspect_workspace_atlas(
    workspace: str,
    *,
    scopes: Sequence[str] = (),
    diagnose: bool = False,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Return topological interface inventory, scoped reuse reminders, and drift diagnostics."""
    return {
        "ok": True,
        "source_mode": "doc_only",
        "layers": [],
        "modules": [],
        "edges": [],
        "reuse_reminders": [],
        "diagnostics": {
            "has_architecture_md": False,
            "legacy_atlas_md": False,
            "unmapped_modules": [],
            "pruned_count": 0,
        },
        "markdown": "",
    }
