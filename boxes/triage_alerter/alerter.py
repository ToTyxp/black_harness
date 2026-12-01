#!/usr/bin/env python3
"""Run one triage scan over an append-only, allowlisted JSONL file."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from boxes.triage_alerter.state import default_state_dir
from boxes.triage_alerter.triage import DEFAULT_COOLDOWN_SEC, TriageAlerter


class _JsonlSource:
    def __init__(self, path: Path) -> None:
        self._path = path

    def read_outbound_allowlist_batch(self, *, since_cursor: str = "", limit: int = 200) -> tuple[tuple[dict, ...], str]:
        if limit <= 0:
            return (), since_cursor
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return (), since_cursor
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Expected a regular allowlisted JSONL file")
            identity = f"{info.st_dev}:{info.st_ino}"
            previous, _, position = since_cursor.rpartition(":")
            offset = int(position) if previous == identity and position.isascii() and position.isdecimal() else 0
            if offset > info.st_size or (offset and os.pread(fd, 1, offset - 1) != b"\n"):
                offset = 0
            stream.seek(offset)
            records = []
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
                    if len(records) == limit:
                        break
        return tuple(records), f"{identity}:{offset}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-once", action="store_true", help="run a single scan (default)")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    parser.add_argument("--input", type=Path, help="allowlisted JSONL file (defaults to outbound.jsonl in the state directory)")
    parser.add_argument("--cooldown-sec", type=int, default=DEFAULT_COOLDOWN_SEC)
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)
    if args.cooldown_sec < 0 or args.limit <= 0:
        parser.error("cooldown must be nonnegative and batch limit must be positive")
    state_dir = args.state_dir.expanduser()
    source = _JsonlSource(args.input.expanduser() if args.input else state_dir / "outbound.jsonl")
    alerter = TriageAlerter(source, state_dir, cooldown_sec=args.cooldown_sec)
    print(json.dumps(alerter.run_once(limit=args.limit)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
