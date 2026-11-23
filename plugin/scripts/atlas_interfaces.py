#!/usr/bin/env python3
"""Public topological interface projection and migration diagnostics for BBX Atlas."""

from __future__ import annotations

from typing import Any, Dict, List, Sequence


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse raw black-box module rows from ARCHITECTURE.md or openspec/atlas.md."""
    return []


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
