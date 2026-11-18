#!/usr/bin/env python3
"""Role B helper: Safely inspect OPEN inbox tickets with local-only raw diagnostics,
and append RESOLVE records under exclusive flock without clobbering concurrent Role A writes."""

import argparse
import datetime as dt
import fcntl
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import telemetry_store  # noqa: E402
import triage_mailer  # noqa: E402


def list_inbox() -> dict:
    log_dir = telemetry_store.get_log_dir()
    inbox_path = os.path.join(log_dir, "inbox.jsonl")
    notif_path = os.path.join(log_dir, "notifications.jsonl")
    records = triage_mailer.load_jsonl(inbox_path)

    opened: dict[str, dict] = {}
    resolved_ids: set[str] = set()
    for r in records:
        op = r.get("op")
        tid = r.get("ticket_id")
        if not tid:
            continue
        if op == "OPEN":
            opened[tid] = r
        elif op == "RESOLVE":
            resolved_ids.add(tid)

    open_tickets = [t for tid, t in opened.items() if tid not in resolved_ids]
    needed_eids = {eid for t in open_tickets for eid in (t.get("event_ids") or [])}
    local_events = telemetry_store.lookup_local_events(needed_eids, log_dir=log_dir)

    enriched = []
    for t in open_tickets:
        ev_details = []
        for eid in t.get("event_ids") or []:
            ev = local_events.get(eid)
            if ev:
                ev_details.append(ev)
        enriched.append({**t, "local_events": ev_details})

    uncertain_notifs = [
        n for n in triage_mailer.load_jsonl(notif_path) if n.get("state") == "DELIVERY_UNCERTAIN"
    ]
    return {"open_count": len(enriched), "open_tickets": enriched, "uncertain_notifications": uncertain_notifs}


def resolve_ticket(ticket_id: str, commit_sha: str, note: str) -> dict:
    log_dir = telemetry_store.get_log_dir()
    telemetry_store.ensure_private_dir(log_dir)
    lock_path = os.path.join(log_dir, ".triage.lock")
    inbox_path = os.path.join(log_dir, "inbox.jsonl")

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        rec = {
            "op": "RESOLVE",
            "ticket_id": ticket_id,
            "resolved_by_commit": commit_sha,
            "note": note,
            "resolved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        triage_mailer.append_jsonl_fsync(inbox_path, [rec])
        return rec
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_res = sub.add_parser("resolve")
    p_res.add_argument("--ticket-id", required=True)
    p_res.add_argument("--commit", default="manual")
    p_res.add_argument("--note", default="")
    args = ap.parse_args()

    if args.cmd == "list":
        print(json.dumps(list_inbox(), ensure_ascii=False, indent=2))
    elif args.cmd == "resolve":
        print(json.dumps(resolve_ticket(args.ticket_id, args.commit, args.note), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
