#!/usr/bin/env python3
"""Standalone post-hoc composition root wiring FactLedger into posthoc_steward (decoupled from bbx-runtime)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Sequence

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from boxes.arch_atlas import ArchAtlasEngine
from boxes.fact_ledger import FactLedger
from boxes.posthoc_steward.cli import main as steward_main


def _resolve_log_dir() -> Path:
    raw = (
        os.environ.get("BBX_LOG_DIR", "").strip()
        or os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip()
        or "~/.gemini-codex-runs/logs"
    )
    return Path(raw).expanduser().resolve()


def main(argv: Sequence[str] | None = None) -> int:
    ledger = FactLedger(_resolve_log_dir())
    atlas = ArchAtlasEngine()
    return steward_main(list(argv) if argv is not None else None, ledger=ledger, atlas=atlas)


if __name__ == "__main__":
    raise SystemExit(main())
