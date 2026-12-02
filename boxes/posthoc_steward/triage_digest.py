"""Two-phase FactLedger anomaly triage, postmortem draft generation, and timeout-safe stdlib SMTP digest."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import email.message
import fcntl
import hashlib
import os
from pathlib import Path
import re
import smtplib
import ssl
import stat
import time
from typing import Any

from contracts.ledger_contract import FactLedgerPort, VALID_ACTIONS, VALID_ANOMALY_TYPES, VALID_COMPONENTS

from .store import PatrolStoreError, StewardWorkspace, open_private_dir, read_json_if_exists, write_atomic_json, write_atomic_text

DEFAULT_ALERT_COOLDOWN_SEC = 86400
DEFAULT_SMTP_TIMEOUT_SEC = 15
_CRITICAL_ANOMALIES = frozenset({"HOOK_FAIL_CLOSED", "SUBAGENT_GUARD_DENY", "GIT_FENCE_DENY"})
_FINGERPRINT_FIELDS = ("repo_hash", "component", "action", "anomaly_type")


def _digest_id(prefix: str, raw: str) -> str:
    return prefix + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _enum_str(value: Any, allowed: frozenset[str], default: str) -> str:
    return value if type(value) is str and value in allowed else default


def _normalize_anomaly_record(record: Mapping[str, Any], fallback_minute: str) -> dict[str, str] | None:
    anomaly = _enum_str(record.get("anomaly_type"), VALID_ANOMALY_TYPES, "NONE")
    event_id = record.get("event_id")
    if anomaly == "NONE" or type(event_id) is not str or not re.fullmatch(r"evt_[0-9]{8}_[a-f0-9]{12}", event_id):
        return None
    r_hash = record.get("repo_hash")
    if type(r_hash) is not str or not re.fullmatch(r"repo_[a-f0-9]{12}", r_hash):
        r_hash = "unknown"
    ts_min = record.get("ts_minute")
    if type(ts_min) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z", ts_min):
        ts_min = fallback_minute
    return {
        "event_id": event_id,
        "ts_minute": ts_min,
        "repo_hash": r_hash,
        "component": _enum_str(record.get("component"), VALID_COMPONENTS, "other"),
        "action": _enum_str(record.get("action"), VALID_ACTIONS, "other_tool"),
        "anomaly_type": anomaly,
    }


def _render_postmortem_draft(ticket: Mapping[str, Any]) -> str:
    return (
        f"# 异常复盘草稿：{ticket['component']} · {ticket['anomaly_type']}\n\n"
        "## Executive summary\n\n"
        f"账本脱敏巡检捕获到 `{ticket['component']}` 在执行 `{ticket['action']}` 期间累计触发 {ticket['occurrence_count']} 次 `{ticket['anomaly_type']}` 异常（首次时间窗 `{ticket['first_seen_at']}`，最近时间窗 `{ticket['last_seen_at']}`，工单号 `{ticket['ticket_id']}`）。\n\n"
        "## Trigger and root cause\n\n"
        "待结合本地诊断核查具体触发输入与边界缺口。\n\n"
        "## Guardrails\n\n"
        "- 待补充：在修复提交中将防复发门禁链接至对应的 `scripts/checks/` 检查脚本或 `tests/` 回归用例，随后执行 `bbx-steward triage-resolve` 销账。\n"
    )


def triage_ledger_anomalies(
    steward: StewardWorkspace,
    ledger: FactLedgerPort,
    *,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Phase A: Drain all unread outbound allowlist batches, fold into tickets, and persist cursor atomically."""
    now = time.time() if now_epoch is None else now_epoch
    fallback_min = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    registered_hashes = {item["repo_hash"] for item in steward.list_repos(enabled_only=True)}

    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir("triage", dir_fd=root_fd, create=True) as triage_fd:
            lock_fd = os.open(".triage.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=triage_fd)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                state = read_json_if_exists(triage_fd, "state.json", {"cursor": "", "tickets": {}, "health": {}})
                cursor = str(state.get("cursor") or "")
                tickets: dict[str, dict[str, Any]] = dict(state.get("tickets") or {})
                seen_events = {eid for t in tickets.values() for eid in t.get("event_ids", ())}

                total_scanned = 0
                grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
                while True:
                    batch, next_cur = ledger.read_outbound_allowlist_batch(since_cursor=cursor, limit=200)
                    total_scanned += len(batch)
                    for raw in batch:
                        ev = _normalize_anomaly_record(raw, fallback_min)
                        if ev is None or ev["event_id"] in seen_events:
                            continue
                        seen_events.add(ev["event_id"])
                        fp = _digest_id("fp_", "|".join(ev[k] for k in _FINGERPRINT_FIELDS))
                        grouped[fp].append(ev)
                    if next_cur == cursor or not batch:
                        cursor = next_cur
                        break
                    cursor = next_cur

                active_by_fp = {t["fingerprint"]: t for t in tickets.values() if t.get("status") == "OPEN"}
                opened = 0
                drafted_postmortems: list[str] = []

                for fp, evs in grouped.items():
                    first = evs[0]
                    first_seen = min(e["ts_minute"] for e in evs)
                    last_seen = max(e["ts_minute"] for e in evs)
                    ticket = active_by_fp.get(fp)
                    if ticket is None:
                        tid = _digest_id("tkt_", f"{fp}:{first['event_id']}")
                        ticket = tickets[tid] = {
                            "ticket_id": tid,
                            "fingerprint": fp,
                            "status": "OPEN",
                            "event_ids": [],
                            "occurrence_count": 0,
                            "first_seen_at": first_seen,
                            "last_seen_at": last_seen,
                            "last_notified_at": None,
                            "last_notified_count": 0,
                            **{k: first[k] for k in _FINGERPRINT_FIELDS},
                        }
                        active_by_fp[fp] = ticket
                        opened += 1
                    ticket["event_ids"].extend(e["event_id"] for e in evs)
                    ticket["occurrence_count"] = len(ticket["event_ids"])
                    ticket["first_seen_at"] = min(ticket["first_seen_at"], first_seen)
                    ticket["last_seen_at"] = max(ticket["last_seen_at"], last_seen)

                    if (
                        ticket["repo_hash"] in registered_hashes
                        and (ticket["occurrence_count"] >= 2 or ticket["anomaly_type"] in _CRITICAL_ANOMALIES)
                    ):
                        with open_private_dir(ticket["repo_hash"], dir_fd=root_fd, create=True) as repo_fd:
                            with open_private_dir("postmortem_drafts", dir_fd=repo_fd, create=True) as pm_fd:
                                fname = f"{ticket['ticket_id']}.md"
                                write_atomic_text(pm_fd, fname, _render_postmortem_draft(ticket))
                                drafted_postmortems.append(f"{ticket['repo_hash']}/postmortem_drafts/{fname}")

                state["cursor"] = cursor
                state["tickets"] = tickets
                write_atomic_json(triage_fd, "state.json", state)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    return {
        "scanned_events": total_scanned,
        "new_anomalies": sum(len(v) for v in grouped.values()),
        "opened_tickets": opened,
        "open_tickets": sum(1 for t in tickets.values() if t.get("status") == "OPEN"),
        "postmortem_drafts": drafted_postmortems,
    }


def record_steward_health(steward: StewardWorkspace, status: str, detail: str = "") -> None:
    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir("triage", dir_fd=root_fd, create=True) as triage_fd:
            lock_fd = os.open(".triage.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=triage_fd)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                state = read_json_if_exists(triage_fd, "state.json", {"cursor": "", "tickets": {}, "health": {}})
                state["health"] = {
                    "status": status,
                    "detail": detail[:300],
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                write_atomic_json(triage_fd, "state.json", state)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)


def list_open_tickets(steward: StewardWorkspace) -> list[dict[str, Any]]:
    if not (steward.root / "triage").exists():
        return []
    with open_private_dir(steward.root, create=False) as root_fd:
        with open_private_dir("triage", dir_fd=root_fd, create=False) as triage_fd:
            state = read_json_if_exists(triage_fd, "state.json", {"tickets": {}})
            tickets = state.get("tickets") or {}
            return sorted(
                (dict(t) for t in tickets.values() if isinstance(t, dict) and t.get("status") == "OPEN"),
                key=lambda item: str(item.get("last_seen_at") or ""),
                reverse=True,
            )


def resolve_ticket(steward: StewardWorkspace, ticket_id: str, *, commit_sha: str = "manual", note: str = "") -> dict[str, Any]:
    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir("triage", dir_fd=root_fd, create=True) as triage_fd:
            lock_fd = os.open(".triage.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=triage_fd)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                state = read_json_if_exists(triage_fd, "state.json", {"cursor": "", "tickets": {}, "health": {}})
                tickets = state.get("tickets") or {}
                if ticket_id not in tickets:
                    raise PatrolStoreError(f"Unknown anomaly ticket: {ticket_id}")
                ticket = tickets[ticket_id]
                ticket["status"] = "RESOLVED"
                ticket["resolved_sha"] = commit_sha
                ticket["resolved_note"] = note[:500]
                ticket["resolved_at"] = datetime.now(timezone.utc).isoformat()
                write_atomic_json(triage_fd, "state.json", state)
                return dict(ticket)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)


def load_smtp_config(config_dir: Path | None = None) -> dict[str, str]:
    cfg_root = Path(
        config_dir
        if config_dir is not None
        else os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or "~/.config/bbx-runtime"
    ).expanduser()
    env_file = cfg_root / "steward.env"
    parsed: dict[str, str] = {}
    if os.path.lexists(env_file):
        fd = os.open(env_file, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise PatrolStoreError("steward.env must be a regular file owned by current user")
            if stat.S_IMODE(st.st_mode) & 0o077:
                raise PatrolStoreError("steward.env must have 0600 permissions (no group/world access)")
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                for raw_line in stream:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    parsed[k.strip()] = v.strip().strip('"').strip("'")
        finally:
            os.close(fd)

    for key in ("BBX_SMTP_HOST", "BBX_SMTP_PORT", "BBX_SMTP_MODE", "BBX_SMTP_USER", "BBX_SMTP_PASS", "BBX_SMTP_FROM", "BBX_SMTP_TO"):
        if os.environ.get(key):
            parsed[key] = os.environ[key].strip()
    return parsed


def send_stdlib_smtp_email(
    smtp_cfg: Mapping[str, str],
    subject: str,
    body: str,
    *,
    timeout: int = DEFAULT_SMTP_TIMEOUT_SEC,
) -> None:
    host = smtp_cfg.get("BBX_SMTP_HOST", "").strip()
    to_addr = smtp_cfg.get("BBX_SMTP_TO", "").strip()
    if not host or not to_addr:
        raise ValueError("Incomplete SMTP host or recipient")
    port = int(smtp_cfg.get("BBX_SMTP_PORT") or "465")
    mode = (smtp_cfg.get("BBX_SMTP_MODE") or ("ssl" if port == 465 else "starttls")).strip().lower()
    user = smtp_cfg.get("BBX_SMTP_USER", "").strip()
    password = smtp_cfg.get("BBX_SMTP_PASS", "")
    from_addr = smtp_cfg.get("BBX_SMTP_FROM", "").strip() or user or "bbx-steward@localhost"

    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)

    tls_ctx = ssl.create_default_context()
    client: smtplib.SMTP
    if mode == "ssl":
        client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=tls_ctx)
    else:
        client = smtplib.SMTP(host, port, timeout=timeout)

    try:
        client.ehlo()
        if mode == "starttls":
            client.starttls(context=tls_ctx)
            client.ehlo()
        if user and password:
            client.login(user, password)
        client.send_message(msg)
    finally:
        # Ignore post-DATA quit() timeout/disconnect so delivered mail is never re-sent in a loop
        try:
            client.quit()
        except Exception:
            try:
                client.close()
            except Exception:
                pass


def publish_digest_and_notify(
    steward: StewardWorkspace,
    repo_summaries: list[dict[str, Any]],
    *,
    cooldown_sec: int = DEFAULT_ALERT_COOLDOWN_SEC,
    config_dir: Path | None = None,
    smtp_sender: Callable[[Mapping[str, str], str, str], None] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Phase B: Render consolidated path-free digest and send cooldown-protected email if actionable items exist."""
    now = time.time() if now_epoch is None else now_epoch
    open_tickets = list_open_tickets(steward)
    due_tickets = [
        t for t in open_tickets
        if t.get("last_notified_at") is None
        or (now - float(t["last_notified_at"]) >= cooldown_sec and int(t.get("occurrence_count", 0)) > int(t.get("last_notified_count", 0)))
    ]

    total_added_dead = sum(len(r.get("dead_code", {}).get("added_findings") or ()) for r in repo_summaries)
    total_new_patrol = sum(len(r.get("patrol", {}).get("created_issue_ids") or ()) for r in repo_summaries)
    total_staged_notes = sum(len(r.get("archive", {}).get("staged_notes") or ()) for r in repo_summaries)

    if total_added_dead == 0 and total_new_patrol == 0 and total_staged_notes == 0 and not due_tickets:
        return {"digest_path": None, "email_status": "NONE_SILENT", "notified_tickets": 0}

    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines: list[str] = [
        f"# BBX Post-Hoc Steward Digest ({stamp})",
        "",
        f"- New dead-code regressions: {total_added_dead}",
        f"- New verified subtraction/patrol drafts: {total_new_patrol}",
        f"- New staged `.agents/notes/` drafts: {total_staged_notes}",
        f"- Due runtime anomaly tickets: {len(due_tickets)}",
        "",
    ]

    for r in repo_summaries:
        r_hash = r.get("repo_hash", "unknown")
        r_label = f"{r.get('repo_name', 'repo')} ({r_hash})"
        added = r.get("dead_code", {}).get("added_findings") or []
        retired = int(r.get("dead_code", {}).get("retired_count") or 0)
        created_issues = r.get("patrol", {}).get("created_issue_ids") or []
        staged_n = r.get("archive", {}).get("staged_notes") or []
        if not (added or retired or created_issues or staged_n):
            continue
        lines.append(f"## Repository: {r_label}")
        if added:
            lines.append(f"- Mechanical dead-code additions ({len(added)}):")
            for item in added[:10]:
                lines.append(f"  - [{item['ecosystem']}:{item['rule_id']}] `{item['symbol']}`")
        if retired:
            lines.append(f"- Baseline debt retired: {retired}")
        if created_issues:
            lines.append(f"- Confirmed patrol drafts: {', '.join(created_issues)}")
        if staged_n:
            lines.append(f"- Ready-to-apply note drafts ({len(staged_n)}): run `bbx-steward apply-notes <repo>`")
        lines.append("")

    if due_tickets:
        lines.append("## Runtime Anomaly Postmortem Queue")
        for t in due_tickets[:15]:
            lines.append(
                f"- `{t['ticket_id']}` | `{t['repo_hash']}` | `{t['component']}.{t['action']}` -> `{t['anomaly_type']}` (count={t['occurrence_count']})"
            )
        lines.append("")

    lines.append("Run `bbx-steward status` locally to inspect full details and apply staged notes.")
    body = "\n".join(lines) + "\n"

    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir("digests", dir_fd=root_fd, create=True) as dig_fd:
            write_atomic_text(dig_fd, f"{stamp}.md", body)
    digest_path = str(steward.root / "digests" / f"{stamp}.md")

    smtp_cfg = load_smtp_config(config_dir)
    if not smtp_cfg.get("BBX_SMTP_HOST") or not smtp_cfg.get("BBX_SMTP_TO"):
        return {"digest_path": digest_path, "email_status": "SKIPPED_UNCONFIGURED", "notified_tickets": 0}

    subject = (
        f"[BBX Steward] dead={total_added_dead} patrol={total_new_patrol} "
        f"notes={total_staged_notes} alerts={len(due_tickets)}"
    )
    sender = smtp_sender or send_stdlib_smtp_email
    try:
        sender(smtp_cfg, subject, body)
    except Exception as exc:
        return {
            "digest_path": digest_path,
            "email_status": "FAILED_RETRYABLE",
            "error": str(exc)[:200],
            "notified_tickets": 0,
        }

    # Mark due tickets notified immediately after successful send_message
    if due_tickets:
        due_ids = {t["ticket_id"] for t in due_tickets}
        with open_private_dir(steward.root, create=True) as root_fd:
            with open_private_dir("triage", dir_fd=root_fd, create=True) as triage_fd:
                lock_fd = os.open(".triage.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=triage_fd)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    state = read_json_if_exists(triage_fd, "state.json", {"cursor": "", "tickets": {}, "health": {}})
                    for tid in due_ids:
                        if tid in state.get("tickets", {}):
                            state["tickets"][tid]["last_notified_at"] = now
                            state["tickets"][tid]["last_notified_count"] = state["tickets"][tid].get("occurrence_count", 1)
                    write_atomic_json(triage_fd, "state.json", state)
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)

    return {
        "digest_path": digest_path,
        "email_status": "SENT",
        "notified_tickets": len(due_tickets),
    }
