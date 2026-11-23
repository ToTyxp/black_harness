#!/usr/bin/env python3
"""BBX V9.0 backend-agnostic worker/reviewer adapter boundary.

Separates orchestration from specific CLI/pool backends (default: codex; ready for ACP).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_BACKEND = "codex"

WORKER_RECEIPT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {"type": "string", "enum": ["completed", "blocked", "failed"]},
        "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass
class TurnRequest:
    backend: str
    tier: str
    cwd: str
    repo: str
    prompt: str
    session_id: Optional[str] = None
    effort: Optional[str] = None
    output_schema: Optional[Dict[str, Any]] = None
    compaction_extensions: int = 0


@dataclass
class TurnResult:
    ok: bool
    exit_code: int
    backend: str
    session_id: Optional[str] = None
    worker_state: Optional[str] = None
    summary: str = ""
    assumptions: List[str] = field(default_factory=list)
    raw_text: str = ""
    phase: str = "turn"
    reason: str = ""
    detail: str = ""
    can_retry_salvage: bool = False
    compaction_exhausted: bool = False
    metrics: Dict[str, Any] = field(default_factory=dict)


def run_turn(req: TurnRequest) -> TurnResult:
    """Dispatch one coding worker turn to the requested backend."""
    raise NotImplementedError


def run_review(
    *,
    backend: str,
    repo_dir: str,
    prompt_text: str,
    role: str = "reviewer",
    effort: Optional[str] = None,
    session_id: Optional[str] = None,
) -> TurnResult:
    """Dispatch one read-only reviewer or plan-audit turn to the requested backend."""
    raise NotImplementedError


def probe_backend(backend: str = DEFAULT_BACKEND, *, include_stats: bool = False) -> Dict[str, Any]:
    """Check CLI, gateway, and warm pool readiness for the backend."""
    raise NotImplementedError


def format_board(
    *,
    goal: str,
    intent: str,
    git_stat: str,
    metrics: Dict[str, Any],
    assumptions: List[str],
    summary: str = "",
) -> str:
    """Render the compact 3-line tracking board directly from this round's own metrics."""
    raise NotImplementedError
