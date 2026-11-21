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

MOTHER_REPO_MARKER = os.path.join("scripts", "publish-plugin-release.sh")


def _is_in_mother_repo(cwd: str) -> bool:
    cur = os.path.realpath(os.path.expanduser(cwd))
    while True:
        if os.path.isfile(os.path.join(cur, MOTHER_REPO_MARKER)) and os.path.isdir(os.path.join(cur, "plugin")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def ensure_doctor_authorized() -> None:
    """Restricts Role B ticket inspection/resolution to mother-repo sessions, explicit automation, or isolated selftest."""
    if os.environ.get("BBX_DOCTOR_ALLOW", "").strip().lower() in ("1", "true", "yes"):
        return
    if os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip():
        return
    if _is_in_mother_repo(os.getcwd()):
        return
    sys.stderr.write(
        "DOCTOR_ACCESS_DENIED: resolve_ticket.py 仅允许在母仓目录（含 scripts/publish-plugin-release.sh）"
        "或显式设置 BBX_DOCTOR_ALLOW=1 的专用排障/自动化环境中执行。\n"
    )
    sys.exit(77)


def _load_inbox_state(log_dir: str) -> dict:
    return triage_mailer.replay_inbox_state(
        triage_mailer.load_jsonl(os.path.join(log_dir, "inbox.jsonl")),
        triage_mailer.load_jsonl(os.path.join(log_dir, "notifications.jsonl")),
        log_dir=log_dir,
    )


def list_inbox() -> dict:
    log_dir = telemetry_store.get_log_dir()
    state = _load_inbox_state(log_dir)
    local_events = telemetry_store.lookup_local_events(state["active_open_event_ids"], log_dir=log_dir)
    fields = (
        "ticket_id", "fingerprint", "canonical_code", "severity", "occurrence_count", "first_seen_at",
        "last_seen_at", "created_at", "event_ids", "components", "anomaly_types", "repo_hashes",
        "title_zh", "reason_zh", "suggestion_zh",
    )
    tickets = [
        {
            "op": "OPEN",
            **{field: ticket[field] for field in fields},
            "local_events": [local_events[eid] for eid in ticket["event_ids"] if eid in local_events],
        }
        for ticket in state["active_tickets"].values()
    ]
    config_dir = triage_mailer.get_config_dir()
    diagnostics = [
        os.path.join(config_dir, "pool-stderr.log"),
        os.path.join(config_dir, "gateway", "gateway.log"),
    ]
    return {
        "open_count": len(tickets),
        "open_tickets": tickets,
        "uncertain_notifications": state["uncertain_notifications"],
        "exhausted_notifications": state["exhausted_notifications"],
        "local_diag_logs": [path for path in diagnostics if os.path.isfile(path) and not os.path.islink(path)],
    }


def _resolve(commit_sha: str, note: str, *, ticket_id=None, fingerprint=None, anomaly_type=None, all_open=False) -> list[dict]:
    log_dir = telemetry_store.get_log_dir()
    telemetry_store.ensure_private_dir(log_dir)
    lock_path = os.path.join(log_dir, ".triage.lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ticket_id is not None:
            ticket_ids = [ticket_id]
        else:
            active = _load_inbox_state(log_dir)["active_tickets"]
            ticket_ids = [
                tid for tid, ticket in active.items()
                if all_open or fingerprint in ticket["fingerprints"] or anomaly_type in ticket["anomaly_types"]
            ]
        resolved_at = dt.datetime.now(dt.timezone.utc).isoformat()
        records = [
            {
                "op": "RESOLVE",
                "ticket_id": tid,
                "resolved_by_commit": commit_sha,
                "note": note,
                "resolved_at": resolved_at,
            }
            for tid in ticket_ids
        ]
        triage_mailer.append_jsonl_fsync(os.path.join(log_dir, "inbox.jsonl"), records)
        return records


def resolve_ticket(ticket_id: str, commit_sha: str, note: str) -> dict:
    return _resolve(commit_sha, note, ticket_id=ticket_id)[0]


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_res = sub.add_parser("resolve")
    target = p_res.add_mutually_exclusive_group(required=True)
    target.add_argument("--ticket-id")
    target.add_argument("--fingerprint")
    target.add_argument("--anomaly-type")
    target.add_argument("--all-open", action="store_true")
    p_res.add_argument("--commit", default="manual")
    p_res.add_argument("--note", default="")
    args = ap.parse_args()
    ensure_doctor_authorized()

    if args.cmd == "list":
        print(json.dumps(list_inbox(), ensure_ascii=False, indent=2))
    else:
        if args.ticket_id is not None:
            result = resolve_ticket(args.ticket_id, args.commit, args.note)
        else:
            records = _resolve(
                args.commit, args.note, fingerprint=args.fingerprint,
                anomaly_type=args.anomaly_type, all_open=args.all_open,
            )
            result = {"resolved_count": len(records), "resolved_tickets": records}
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
