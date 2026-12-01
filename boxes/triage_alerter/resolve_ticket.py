#!/usr/bin/env python3
"""List open local triage tickets or resolve a ticket by ID."""

import argparse
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from boxes.triage_alerter.state import default_state_dir, list_open_tickets, resolve_ticket


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--ticket-id", required=True)
    resolve.add_argument("--commit", default="manual")
    resolve.add_argument("--note", default="")
    args = parser.parse_args(argv)
    state_dir = args.state_dir.expanduser()
    if args.command == "list":
        tickets = list_open_tickets(state_dir)
        result = {"open_count": len(tickets), "open_tickets": tickets}
    else:
        try:
            result = resolve_ticket(state_dir, args.ticket_id, args.commit, args.note)
        except ValueError as exc:
            resolve.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
