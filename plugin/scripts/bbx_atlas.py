#!/usr/bin/env python3
"""Read-only blackbox atlas graph built from live Git files and optional ARCHITECTURE.md rows."""

from typing import Any, Dict, List

PLACEHOLDER_LAYER = {"id": "L0", "label": "入口", "why": "", "ai_named": False}


def empty_graph(source_mode: str = "doc_only") -> Dict[str, Any]:
    return {"layers": [], "nodes": [], "edges": [], "pruned_count": 0, "source_mode": source_mode}


def build_atlas_graph(workspace: str, parsed_rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Return the atlas graph contract for the panel.

    Contract (all paths repository-relative, never absolute):
      layers: [{id: "L0".."L5", label, why, ai_named}]  2~6 layers, top = entry, bottom = leaves
      nodes:  [{id, label, tag, layer, only_does, never_does, path, hot, active_goal, unmapped}]
      edges:  [{from, to}]  caller -> callee
      pruned_count: int, source_mode: "hybrid" | "code_only" | "doc_only"
    """
    if not workspace or not parsed_rows:
        return empty_graph()
    graph = empty_graph()
    graph["layers"] = [dict(PLACEHOLDER_LAYER)]
    graph["nodes"] = [
        {
            "id": row["module_id"], "label": row["module_id"], "tag": "", "layer": "L0",
            "only_does": row.get("only_does", ""), "never_does": row.get("never_does", ""),
            "path": "", "hot": False, "active_goal": "", "unmapped": False,
        }
        for row in parsed_rows
    ]
    return graph
