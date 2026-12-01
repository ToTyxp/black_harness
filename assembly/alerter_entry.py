#!/usr/bin/env python3
"""Composition entry point binding FactLedgerPort (or --input JSONL) into standalone TriageAlerter."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from boxes.fact_ledger import FactLedger
from boxes.triage_alerter import TriageAlerter
from boxes.triage_alerter.alerter import _JsonlSource
from boxes.triage_alerter.state import default_state_dir
from boxes.triage_alerter.triage import DEFAULT_COOLDOWN_SEC


def _resolve_log_dir(override: Path | None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    raw = (
        os.environ.get("BBX_LOG_DIR", "").strip()
        or os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip()
        or "~/.gemini-codex-runs/logs"
    )
    return Path(raw).expanduser().resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-once", action="store_true", help="execute one incremental triage scan")
    parser.add_argument("--log-dir", type=Path, help="fact ledger root directory")
    parser.add_argument("--input", type=Path, help="optional allowlisted JSONL file")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    parser.add_argument("--cooldown-sec", type=int, default=DEFAULT_COOLDOWN_SEC)
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)
    if args.cooldown_sec < 0 or args.limit <= 0:
        parser.error("cooldown must be nonnegative and batch limit must be positive")
    source = _JsonlSource(args.input.expanduser()) if args.input is not None else FactLedger(_resolve_log_dir(args.log_dir))
    alerter = TriageAlerter(source, args.state_dir.expanduser(), cooldown_sec=args.cooldown_sec)
    sys.stdout.write(json.dumps(alerter.run_once(limit=args.limit), ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
