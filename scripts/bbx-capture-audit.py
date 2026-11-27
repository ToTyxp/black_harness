#!/usr/bin/env python3
"""BBX V9.0 external capture rehearsal and dual-source compliance auditor CLI."""

import argparse
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def build_parser():
    parser = argparse.ArgumentParser(prog="bbx-capture-audit.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    reh = sub.add_parser("rehearse", help="Run isolated full-flow capture rehearsal and audit.")
    reh.add_argument("--plugin-root", type=Path, default=SCRIPT_DIR.parent / "plugin")
    reh.add_argument("--out-dir", type=Path, default=None)
    reh.add_argument("--live-codex", action="store_true", help="Transparently wrap real codex CLI over configured local loopback proxy.")
    reh.add_argument("--codex-bin", default="", help="Explicit real codex executable when --live-codex is set.")
    reh.add_argument("--strict", action=argparse.BooleanOptionalAction, default=True)
    reh.add_argument("--keep-sandbox", action="store_true")

    aud = sub.add_parser("audit-bundle", help="Audit an existing capture bundle directory.")
    aud.add_argument("--bundle-dir", type=Path, required=True)
    aud.add_argument("--out-dir", type=Path, default=None)
    aud.add_argument("--strict", action="store_true", default=False)

    ses = sub.add_parser("audit-session", help="Audit a real Antigravity transcript + local events (+ optional live-codex capture).")
    ses.add_argument("--transcript", type=Path, required=True)
    ses.add_argument("--subagent-transcript", type=Path, action="append", default=[])
    ses.add_argument("--events-dir", type=Path, default=None)
    ses.add_argument("--capture-log", type=Path, default=None)
    ses.add_argument("--plugin-root", type=Path, default=SCRIPT_DIR.parent / "plugin")
    ses.add_argument("--out-dir", type=Path, required=True)
    ses.add_argument("--strict", action="store_true", default=False)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "rehearse":
        from bbx_capture import rehearsal
        return rehearsal.run_cli(args)
    from bbx_capture import auditor
    try:
        if args.command == "audit-bundle":
            return auditor.run_audit_bundle_cli(args)
        return auditor.run_audit_session_cli(args)
    except auditor.AuditInputError as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
