#!/usr/bin/env python3
"""Role A: Scheduled incremental triage & crash-safe SMTP alerter.

A complete-line cursor and append-only journals support fingerprint deduplication,
SMTP crash recovery, and notification-derived cooldown. The API receives allowlisted
event metadata, and SMTP receives canonical ticket metadata.
"""

import argparse
import datetime as dt
import email.message
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import smtplib
import ssl
import subprocess
import sys
from tempfile import NamedTemporaryFile
import urllib.parse
import urllib.request
from typing import Optional

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

import telemetry_store  # noqa: E402
from guards.defaults import (  # noqa: E402
    DEFAULT_ALERT_COOLDOWN_SEC,
    DEFAULT_ALERT_MAX_RETRIES,
    DEFAULT_TELEMETRY_RETENTION_DAYS,
    DEFAULT_TRIAGE_MODEL,
    TRIAGE_TIMER_LAUNCHD_LABEL,
)


DEFAULT_COOLDOWN_SEC = DEFAULT_ALERT_COOLDOWN_SEC
DEFAULT_MAX_RETRIES = DEFAULT_ALERT_MAX_RETRIES
DEFAULT_RETENTION_DAYS = DEFAULT_TELEMETRY_RETENTION_DAYS
LOCAL_DIAGNOSTIC_GUIDANCE = (
    "请在母仓会话中运行 resolve_ticket.py list 查看本机详细诊断并销账，或在 /bbx-panel 点击 scan 巡检。"
)
TERMINATED_NOTIFICATION_STATES = {"SENT", "DELIVERY_UNCERTAIN", "PENDING", "FAILED_EXHAUSTED"}


def get_config_dir() -> str:
    override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    if override:
        return os.path.realpath(os.path.expanduser(override))
    return os.path.realpath(os.path.expanduser("~/.config/codex-blackbox"))


def load_env_file(path: str) -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not os.path.isfile(path):
        return cfg
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def ensure_triage_env_template(config_dir: str) -> str:
    telemetry_store.ensure_private_dir(config_dir)
    env_path = os.path.join(config_dir, "triage.env")
    if not os.path.exists(env_path):
        fd = os.open(env_path, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(
                fd,
                (
                    "# Codex-Blackbox Scheduled Triage & Email Alert Configuration (mode 0600)\n"
                    "TRIAGE_API_BASE=https://api.openai.com/v1\n"
                    "TRIAGE_API_KEY=\n"
                    f"TRIAGE_MODEL={DEFAULT_TRIAGE_MODEL}\n"
                    "SMTP_HOST=\n"
                    "SMTP_PORT=465\n"
                    "SMTP_MODE=ssl\n"
                    "SMTP_USER=\n"
                    "SMTP_PASS=\n"
                    "ALERT_FROM_EMAIL=\n"
                    "ALERT_TO_EMAIL=\n"
                    f"ALERT_COOLDOWN_SEC={DEFAULT_COOLDOWN_SEC}\n"
                    f"ALERT_MAX_RETRIES={DEFAULT_MAX_RETRIES}\n"
                    f"TELEMETRY_RETENTION_DAYS={DEFAULT_RETENTION_DAYS}\n"
                ).encode("utf-8"),
            )
        finally:
            os.close(fd)
    return env_path


def sanitize_zh_text(val: object, default: str = "", max_len: int = 120) -> str:
    """Keep local triage prose free of controls and path-like tokens."""
    text = telemetry_store.compact_line(val, len(val)) if isinstance(val, str) else ""
    if not text or re.search(r"(?:[A-Za-z]:\\|/)[^\s/]", text):
        return default
    return text[:max_len].rstrip()


def call_triage_api(outbound_events: list[dict], cfg: dict[str, str]) -> list[dict]:
    api_base = (cfg.get("TRIAGE_API_BASE") or "").rstrip("/")
    api_key = cfg.get("TRIAGE_API_KEY") or ""
    model = cfg.get("TRIAGE_MODEL") or DEFAULT_TRIAGE_MODEL
    if not api_base or not api_key:
        return []

    parsed = urllib.parse.urlparse(api_base)
    allow_mock = os.environ.get("CODEX_BLACKBOX_ALLOW_LOCAL_MOCK") == "1"
    is_local = parsed.hostname in ("127.0.0.1", "localhost")

    if parsed.scheme != "https" and not (allow_mock and is_local and parsed.scheme == "http"):
        raise RuntimeError(f"Refusing insecure TRIAGE_API_BASE scheme: {parsed.scheme}")

    url = f"{api_base}/chat/completions"
    prompt_obj = {
        "instruction": (
            "请参考以下脱敏后的工作流异常元数据，按组件、操作及异常类型编写简体中文说明。"
            "严格返回 JSON，Schema 如下："
            "{\"clusters\": [{"
            "\"title_zh\": \"一句话中文异常标题（<=20字）\", "
            "\"reason_zh\": \"中文原因概括（结合组件/异常类型/错误码，<=60字）\", "
            "\"suggestion_zh\": \"中文排查建议（1句可执行建议，<=60字）\", "
            "\"event_ids\": [\"evt_...\"]"
            "}]}。"
            "严禁编造 event_ids，严禁输出任何文件路径或敏感凭据。"
        ),
        "events": outbound_events,
    }
    # Verify outbound payload contains ONLY allowlisted keys
    req_body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是工作流异常分诊助手。请严格输出符合指定 Schema 的 JSON，"
                        "title_zh/reason_zh/suggestion_zh 必须使用通俗易懂的简体中文，且只能引用输入中提供的 event_ids。"
                    ),
                },
                {"role": "user", "content": json.dumps(prompt_obj, ensure_ascii=False, separators=(",", ":"))},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=req_body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    ctx = ssl.create_default_context() if parsed.scheme == "https" else None
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            resp_json = json.load(resp)
        content = resp_json["choices"][0]["message"]["content"]
        parsed_content = json.loads(content)
        clusters = parsed_content.get("clusters")
        return clusters if isinstance(clusters, list) else []
    except Exception:
        # Graceful degradation (Carbon P1-3): on API timeout/5xx/bad JSON, fall back to deterministic local grouping
        return []


def build_verified_tickets(anomalies: list[dict], raw_clusters: list[dict], *, now=None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    by_id = {str(e["event_id"]): e for e in anomalies if e.get("event_id") is not None}
    grouped: dict[str, list[str]] = {}
    for eid, event in by_id.items():
        grouped.setdefault(telemetry_store.alert_fingerprint(event), []).append(eid)

    notes_by_id = {}
    for cluster in raw_clusters:
        if not isinstance(cluster, dict) or not isinstance(cluster.get("event_ids"), list):
            continue
        for eid in cluster["event_ids"]:
            if not isinstance(eid, str) or not eid or eid not in by_id:
                continue
            if telemetry_store.to_outbound_allowlist_record(by_id[eid])["event_id"] == eid:
                notes_by_id.setdefault(eid, cluster)

    tickets = []
    for fingerprint, eids in grouped.items():
        projected = telemetry_store.to_outbound_allowlist_record(by_id[eids[0]])
        component, atype = projected["component"], projected["anomaly_type"]
        timestamps = [
            parse_utc_timestamp(by_id[eid].get("ts")) or parse_utc_timestamp(by_id[eid].get("ts_minute")) or now
            for eid in eids
        ]
        notes = next((notes_by_id[eid] for eid in eids if eid in notes_by_id), {})
        tid = _digest_id("tkt_", ",".join(sorted(eids)))
        tickets.append({
            "op": "OPEN",
            "ticket_id": tid,
            "canonical_code": telemetry_store.canonical_alert_code(component, atype),
            "severity": telemetry_store.default_severity(atype),
            "fingerprint": fingerprint,
            "event_ids": eids,
            "occurrence_count": len(eids),
            "first_seen_at": min(timestamps).isoformat(),
            "last_seen_at": max(timestamps).isoformat(),
            "created_at": now.isoformat(),
            "components": [component],
            "anomaly_types": [atype],
            "repo_hashes": [projected["repo_hash"]],
            "title_zh": sanitize_zh_text(notes.get("title_zh"), f"{component} 发生 {atype} 异常", max_len=60),
            "reason_zh": sanitize_zh_text(notes.get("reason_zh"), f"组件 {component} 触发 {atype} 异常。", max_len=160),
            "suggestion_zh": sanitize_zh_text(notes.get("suggestion_zh"), LOCAL_DIAGNOSTIC_GUIDANCE, max_len=160),
            "notification_id": _digest_id("ntf_", tid),
        })
    return tickets


def _digest_id(prefix: str, value: str) -> str:
    return prefix + hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


class _DataSentTrackingMixin:
    """Tracks whether the RFC 5321 DATA payload + <CRLF>.<CRLF> terminator was transmitted before a disconnect."""

    in_data_cmd: bool = False
    data_payload_sent: bool = False

    def putcmd(self, cmd, args=""):
        if str(cmd).lower() == "data":
            self.in_data_cmd = True
        return super().putcmd(cmd, args)

    def send(self, s):
        super().send(s)
        if self.in_data_cmd and isinstance(s, (bytes, bytearray)) and bytes(s).endswith(b"\r\n.\r\n"):
            self.data_payload_sent = True
            self.in_data_cmd = False


class _PostDataDropTrackerSMTP(_DataSentTrackingMixin, smtplib.SMTP):
    pass


class _PostDataDropTrackerSMTPSSL(_DataSentTrackingMixin, smtplib.SMTP_SSL):
    pass


def validate_smtp_config(cfg: dict[str, str]) -> bool:
    """Validates SMTP configuration BEFORE writing PENDING notifications so bad config never orphans PENDING state."""
    host = (cfg.get("SMTP_HOST") or "").strip()
    to_addr = (cfg.get("ALERT_TO_EMAIL") or "").strip()
    if not host or not to_addr:
        return False
    int(cfg.get("SMTP_PORT") or "465")
    mode = (cfg.get("SMTP_MODE") or "ssl").strip().lower()
    if mode not in ("ssl", "starttls", "plain"):
        raise RuntimeError(f"Unsupported SMTP_MODE {mode!r}: must be 'ssl', 'starttls', or 'plain'.")
    allow_mock = os.environ.get("CODEX_BLACKBOX_ALLOW_LOCAL_MOCK") == "1"
    is_local = host in ("127.0.0.1", "localhost")
    if mode == "plain" and not (allow_mock and is_local):
        raise RuntimeError("Plaintext SMTP is prohibited outside localhost selftest.")
    return True


def _email_token(value: object, pattern: str, fallback: str = "") -> str:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else fallback


def _render_alert(tickets: list[dict], *, is_reminder: bool) -> tuple[str, str]:
    heading = "异常工单提醒" if is_reminder else "新异常工单告警"
    subject = f"[Codex-Blackbox] {heading}（{len(tickets)} 个）"
    lines = [f"Codex-Blackbox {heading}：{len(tickets)} 个工单待处理。", ""]
    for ticket in tickets:
        severity = "HIGH" if ticket.get("severity") == "HIGH" else "MEDIUM"
        severity_zh = "严重" if severity == "HIGH" else "中等"
        tid = _email_token(ticket.get("ticket_id"), r"tkt_[a-f0-9]{12}", "legacy")
        code = _email_token(
            ticket.get("canonical_code") or ticket.get("summary_code"), r"[A-Za-z0-9_-]{1,48}", "ANOMALY_CLUSTER",
        )
        fingerprint = _email_token(ticket.get("fingerprint"), r"fp_[a-f0-9]{16}", "legacy")[:11]
        components = [v for v in ticket.get("components", []) if isinstance(v, str) and v in telemetry_store.VALID_COMPONENTS]
        types = [v for v in ticket.get("anomaly_types", []) if isinstance(v, str) and v in telemetry_store.VALID_ANOMALY_TYPES]
        event_ids = ticket.get("event_ids") or []
        count = ticket.get("occurrence_count")
        if type(count) is not int or count < 0:
            count = len(event_ids)
        safe_ids = [
            eid for v in event_ids[:5] if (eid := _email_token(v, r"evt_[0-9]{8}_[a-f0-9]{12}"))
        ]
        first_seen = parse_utc_timestamp(ticket.get("first_seen_at"))
        last_seen = parse_utc_timestamp(ticket.get("last_seen_at"))
        lines.extend([
            "----------------------------------------",
            f"[{severity_zh} / {severity}] 工单号：{tid}（代码：{code}，指纹：{fingerprint}）",
            f"涉及组件：{','.join(components)} | 异常类型：{','.join(types)} | 事件数：{count}",
            f"首次发现：{first_seen.isoformat() if first_seen else '未知'}",
            f"最近发现：{last_seen.isoformat() if last_seen else '未知'}",
            f"关联事件：{','.join(safe_ids)}",
        ])
    lines.extend(["----------------------------------------", "", LOCAL_DIAGNOSTIC_GUIDANCE])
    return subject, "\n".join(lines)


def send_alert_email_strict_metadata(tickets: list[dict], cfg: dict[str, str], *, is_reminder=False) -> str:
    """Deliver only canonical metadata and classify the SMTP outcome."""
    if not validate_smtp_config(cfg):
        return "SKIPPED_UNCONFIGURED"
    host = (cfg.get("SMTP_HOST") or "").strip()
    to_addr = (cfg.get("ALERT_TO_EMAIL") or "").strip()
    port = int(cfg.get("SMTP_PORT") or "465")
    mode = (cfg.get("SMTP_MODE") or "ssl").strip().lower()
    user = (cfg.get("SMTP_USER") or "").strip()
    pw = (cfg.get("SMTP_PASS") or "").strip()
    from_addr = (cfg.get("ALERT_FROM_EMAIL") or user or "noreply@localhost").strip()

    subject, body = _render_alert(tickets, is_reminder=is_reminder)
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body, charset="utf-8")

    tls_insecure = (cfg.get("SMTP_TLS_INSECURE") or "").strip().lower() in ("1", "true", "yes")
    ctx = ssl._create_unverified_context() if tls_insecure else ssl.create_default_context()
    client = None
    try:
        if mode == "ssl":
            client = _PostDataDropTrackerSMTPSSL(host, port, timeout=20, context=ctx)
        else:
            client = _PostDataDropTrackerSMTP(host, port, timeout=20)
            client.ehlo()
            if mode == "starttls":
                client.starttls(context=ctx)
                client.ehlo()
        if user and pw:
            client.login(user, pw)
        client.send_message(msg)
        try:
            client.quit()
        except Exception:
            pass
        return "SENT"
    except smtplib.SMTPResponseException:
        # An explicit SMTP rejection confirms the server did not queue the message.
        return "FAILED_RETRYABLE"
    except Exception:
        if client is not None and client.data_payload_sent:
            return "DELIVERY_UNCERTAIN"
        return "FAILED_RETRYABLE"
    finally:
        if client is not None:
            client.close()


def write_json_atomic(path: str, obj: dict) -> None:
    tmp_path = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        stream.write((json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(fd)
    os.replace(tmp_path, path)


def append_jsonl_fsync(path: str, records: list[dict]) -> None:
    if not records:
        return
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        # Discard any incomplete last record left by a crash before appending.
        size = end = stream.seek(0, os.SEEK_END)
        while end:
            start = max(0, end - 64 * 1024)
            stream.seek(start)
            newline = stream.read(end - start).rfind(b"\n")
            end = start + newline + 1
            if newline >= 0:
                break
        if end != size:
            stream.truncate(end)
        stream.write(payload)
        stream.flush()
        os.fsync(fd)


def load_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for ln in f:
            if not ln.endswith("\n"):
                continue
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    return out


def read_incremental_complete_events(events_dir: str, cursor_files: dict[str, int]) -> tuple[list[dict], dict[str, int]]:
    new_cursor = dict(cursor_files)
    events: list[dict] = []
    if not os.path.isdir(events_dir):
        return events, new_cursor

    for fn in sorted(os.listdir(events_dir)):
        if not fn.endswith(".jsonl"):
            continue
        fpath = os.path.join(events_dir, fn)
        if not os.path.isfile(fpath):
            continue
        prev_off = int(new_cursor.get(fn, 0))
        fsize = os.path.getsize(fpath)
        if fsize < prev_off:
            prev_off = 0
            new_cursor[fn] = prev_off
        if fsize == prev_off:
            continue
        with open(fpath, "rb") as f:
            f.seek(prev_off)
            chunk = f.read()
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            # Trailing partial line without newline: leave untouched for next pass!
            continue
        complete_bytes = chunk[: last_nl + 1]
        new_cursor[fn] = prev_off + last_nl + 1
        for raw_ln in complete_bytes.decode("utf-8", errors="replace").split("\n"):
            if not raw_ln.strip():
                continue
            try:
                event = json.loads(raw_ln)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events, new_cursor


def parse_utc_timestamp(value: object) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        timestamp = dt.datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=dt.timezone.utc)
        return timestamp.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _replay_ticket_records(inbox_records, *, log_dir=None, local_events=None) -> dict:
    active = {}
    ticket_event_ids = {}
    seen_event_ids: set[str] = set()
    legacy_tids = set()
    for record in inbox_records:
        if not isinstance(record, dict) or not (tid := record.get("ticket_id")):
            continue
        op = record.get("op")
        if op == "RESOLVE":
            active.pop(tid, None)
            ticket_event_ids.pop(tid, None)
            legacy_tids.discard(tid)
            continue
        if op not in ("OPEN", "UPDATE"):
            continue

        key = "event_ids" if op == "OPEN" else "added_event_ids"
        added = [str(eid) for eid in (record.get(key) or []) if eid is not None and str(eid)]
        seen_event_ids.update(added)
        fingerprint = record.get("fingerprint") or ""
        if op == "OPEN":
            created_at = record.get("created_at") or ""
            first_seen_at = record.get("first_seen_at") or created_at
            active[tid] = {
                "ticket_id": tid,
                "canonical_code": record.get("canonical_code") or record.get("summary_code") or "",
                "severity": record.get("severity") or "MEDIUM",
                "fingerprint": fingerprint,
                "fingerprints": set(),
                "event_ids": [],
                "first_seen_at": first_seen_at,
                "last_seen_at": record.get("last_seen_at") or first_seen_at,
                "created_at": created_at,
                **{field: list(record.get(field) or []) for field in ("components", "anomaly_types", "repo_hashes")},
                **{field: record.get(field) or "" for field in ("title_zh", "reason_zh", "suggestion_zh")},
                "pending_notifications": [],
            }
            ticket_event_ids[tid] = set()
            if fingerprint:
                legacy_tids.discard(tid)
            else:
                legacy_tids.add(tid)
        if tid not in active:
            continue

        ticket = active[tid]
        if fingerprint:
            ticket["fingerprints"].add(fingerprint)
        for eid in added:
            if eid not in ticket_event_ids[tid]:
                ticket_event_ids[tid].add(eid)
                ticket["event_ids"].append(eid)
        ticket["occurrence_count"] = len(ticket["event_ids"])
        if op == "UPDATE":
            last_seen = parse_utc_timestamp(record.get("last_seen_at"))
            current = parse_utc_timestamp(ticket["last_seen_at"])
            if last_seen is not None and (current is None or last_seen > current):
                ticket["last_seen_at"] = record["last_seen_at"]
        if nid := record.get("notification_id"):
            ticket["pending_notifications"].append({
                "notification_id": nid,
                "kind": "initial" if op == "OPEN" else "reminder",
            })

    needed = {eid for tid in legacy_tids for eid in ticket_event_ids[tid]}
    if local_events is None:
        local_events = telemetry_store.lookup_local_events(needed, log_dir=log_dir) if needed and log_dir is not None else {}
    for tid in legacy_tids:
        active[tid]["fingerprints"].update(
            telemetry_store.alert_fingerprint(local_events[eid]) for eid in ticket_event_ids[tid] if eid in local_events
        )

    by_fingerprint = {}
    for tid, ticket in active.items():
        fingerprints = ticket["fingerprints"]
        ticket["fingerprint"] = next(iter(fingerprints)) if len(fingerprints) == 1 else ""
        by_fingerprint.update(dict.fromkeys(fingerprints, tid))
    return {
        "active_tickets": active,
        "active_open_event_ids": {eid for ticket_ids in ticket_event_ids.values() for eid in ticket_ids},
        "active_by_fingerprint": by_fingerprint,
        "seen_event_ids": seen_event_ids,
    }


def replay_inbox_state(
    inbox_records, notif_records, *, log_dir=None, local_events=None, max_retries=DEFAULT_MAX_RETRIES,
) -> dict:
    """Derive the active inbox and delivery state from the two append-only journals."""
    state = _replay_ticket_records(inbox_records, log_dir=log_dir, local_events=local_events)
    active = state["active_tickets"]
    persisted = {}
    for tid, ticket in active.items():
        for notification in ticket["pending_notifications"]:
            nid = notification["notification_id"]
            item = persisted.setdefault(nid, {"kind": notification["kind"], "ticket_ids": []})
            if tid not in item["ticket_ids"]:
                item["ticket_ids"].append(tid)

    latest_notif, pending_at, retry_counts = {}, {}, {}
    associated_tids, last_notified = {}, {}
    ever_notified_tids = set()

    def remember_delivery(tids, timestamp):
        if timestamp is not None:
            for tid in tids:
                if tid not in last_notified or timestamp > last_notified[tid]:
                    last_notified[tid] = timestamp

    for record in notif_records:
        if not isinstance(record, dict) or not (nid := record.get("notification_id")):
            continue
        latest_notif[nid] = record
        tids = record.get("ticket_ids") or associated_tids.get(nid) or persisted.get(nid, {}).get("ticket_ids", [])
        associated_tids[nid] = tids
        ever_notified_tids.update(tids)
        status = record.get("state")
        timestamp = parse_utc_timestamp(record.get("ts"))
        if status == "PENDING":
            pending_at[nid] = timestamp
        elif status == "FAILED_RETRYABLE":
            retry_counts[nid] = retry_counts.get(nid, 0) + 1
        elif status == "SENT":
            remember_delivery(tids, timestamp)
        elif status == "DELIVERY_UNCERTAIN":
            remember_delivery(tids, pending_at.get(nid) or timestamp)

    def notification_item(nid, tids, kind):
        return {
            "notification_id": nid,
            "ticket_ids": tids,
            "tickets": [active[tid] for tid in tids],
            "kind": "reminder" if kind == "reminder" else "initial",
            "fail_count": retry_counts.get(nid, 0),
        }

    terminated, uncertain, exhausted = set(), [], []
    retry_queue, exhaustable = [], []
    for nid, record in latest_notif.items():
        status = record.get("state")
        if status in TERMINATED_NOTIFICATION_STATES:
            terminated.add(nid)
        if status == "PENDING":
            remember_delivery(associated_tids[nid], pending_at[nid])
        elif status == "DELIVERY_UNCERTAIN":
            uncertain.append(record)
        elif status == "FAILED_EXHAUSTED":
            exhausted.append(record)
        elif status == "FAILED_RETRYABLE":
            tids = [tid for tid in dict.fromkeys(associated_tids[nid]) if tid in active]
            if tids:
                fallback_kind = "reminder" if nid.startswith("ntf_rem_") else "initial"
                kind = record.get("kind") or persisted.get(nid, {}).get("kind") or fallback_kind
                item = notification_item(nid, tids, kind)
                (exhaustable if item["fail_count"] >= max_retries else retry_queue).append(item)

    for nid, item in persisted.items():
        if nid not in latest_notif:
            retry_queue.append(notification_item(nid, item["ticket_ids"], item["kind"]))
    legacy = sorted(
        tid for tid, ticket in active.items()
        if not ticket["pending_notifications"] and tid not in ever_notified_tids
    )
    if legacy:
        nid = _digest_id("ntf_", ",".join(legacy))
        if nid not in latest_notif and nid not in persisted:
            retry_queue.append(notification_item(nid, legacy, "initial"))

    return {
        **state,
        "latest_notif": latest_notif,
        "retry_counts": retry_counts,
        "terminated_nids": terminated,
        "last_notified_at": {tid: timestamp.isoformat() for tid, timestamp in last_notified.items()},
        "uncertain_notifications": uncertain,
        "exhausted_notifications": exhausted,
        "retry_queue": retry_queue,
        "exhaustable_nids": [item["notification_id"] for item in exhaustable],
    }


def _plan_inbox_ops(candidates, state, now, cooldown_sec):
    pending_tids = {tid for item in state["retry_queue"] for tid in item["ticket_ids"]}
    counts = {}
    ops = []
    suppressed = False
    for candidate in candidates:
        fingerprint = candidate["fingerprint"]
        tid = state["active_by_fingerprint"].get(fingerprint)
        if tid is None:
            ops.append(candidate)
            continue

        eids = candidate["event_ids"]
        count = counts.get(tid, state["active_tickets"][tid]["occurrence_count"]) + len(eids)
        counts[tid] = count
        update = {
            "op": "UPDATE",
            "ticket_id": tid,
            "fingerprint": fingerprint,
            "added_event_ids": eids,
            "occurrence_count": count,
            "last_seen_at": candidate["last_seen_at"],
        }
        if tid not in pending_tids:
            last_notified = parse_utc_timestamp(state["last_notified_at"].get(tid))
            if last_notified is not None and (now - last_notified).total_seconds() < cooldown_sec:
                suppressed = True
            else:
                update["notification_id"] = _digest_id("ntf_rem_", f"{tid}:{','.join(sorted(eids))}")
                pending_tids.add(tid)
        ops.append(update)
    return ops, suppressed


def _notification_record(nid, state, ticket_ids, kind):
    return {
        "notification_id": nid,
        "state": state,
        "ticket_ids": ticket_ids,
        "kind": kind,
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def _deliver_notifications(notif_path, state, cfg, max_retries, email_state):
    exhausted = []
    for nid in state["exhaustable_nids"]:
        latest = state["latest_notif"][nid]
        kind = latest.get("kind") or ("reminder" if nid.startswith("ntf_rem_") else "initial")
        exhausted.append(_notification_record(nid, "FAILED_EXHAUSTED", latest.get("ticket_ids") or [], kind))
    append_jsonl_fsync(notif_path, exhausted)
    queue = state["retry_queue"]
    if not queue:
        return "FAILED_EXHAUSTED" if exhausted else email_state
    if not validate_smtp_config(cfg):
        return "FAILED_EXHAUSTED" if exhausted else "SKIPPED_UNCONFIGURED"

    reached_cap = bool(exhausted)
    for item in queue:
        nid, tids, kind = item["notification_id"], item["ticket_ids"], item["kind"]
        append_jsonl_fsync(notif_path, [_notification_record(nid, "PENDING", tids, kind)])
        email_state = send_alert_email_strict_metadata(item["tickets"], cfg, is_reminder=kind == "reminder")
        results = [_notification_record(nid, email_state, tids, kind)]
        if email_state == "FAILED_RETRYABLE" and item["fail_count"] + 1 >= max_retries:
            results.append(_notification_record(nid, "FAILED_EXHAUSTED", tids, kind))
            reached_cap = True
        append_jsonl_fsync(notif_path, results)
    return "FAILED_EXHAUSTED" if reached_cap else email_state


def _write_cursor(path, files):
    write_json_atomic(path, {"files": files, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()})


def _run_locked(log_dir, cfg):
    cursor_path = os.path.join(log_dir, "triage_cursor.json")
    inbox_path = os.path.join(log_dir, "inbox.jsonl")
    notif_path = os.path.join(log_dir, "notifications.jsonl")
    cooldown_sec = int(cfg.get("ALERT_COOLDOWN_SEC") or DEFAULT_COOLDOWN_SEC)
    max_retries = int(cfg.get("ALERT_MAX_RETRIES") or DEFAULT_MAX_RETRIES)
    retention_days = int(cfg.get("TELEMETRY_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    try:
        with open(cursor_path, encoding="utf-8") as stream:
            cursor_files = json.load(stream).get("files") or {}
    except (OSError, ValueError, AttributeError):
        cursor_files = {}

    batch, next_files = read_incremental_complete_events(os.path.join(log_dir, "events"), cursor_files)
    inbox, notifications = load_jsonl(inbox_path), load_jsonl(notif_path)
    state = replay_inbox_state(inbox, notifications, log_dir=log_dir, max_retries=max_retries)
    retry_count = len(state["retry_queue"])
    anomalies = {}
    for event in batch:
        if event.get("is_anomaly") is True and event.get("event_id") is not None:
            eid = str(event["event_id"])
            if eid and eid not in state["seen_event_ids"]:
                anomalies.setdefault(eid, event)

    ops = []
    suppressed = api_called = False
    if anomalies:
        now = dt.datetime.now(dt.timezone.utc)
        notes = []
        if (cfg.get("TRIAGE_API_BASE") or "").strip() and (cfg.get("TRIAGE_API_KEY") or "").strip():
            outbound_events = [
                telemetry_store.to_outbound_allowlist_record(event)
                for event in anomalies.values()
                if telemetry_store.alert_fingerprint(event) not in state["active_by_fingerprint"]
            ]
            if outbound_events:
                api_called = True
                notes = call_triage_api(outbound_events, cfg)
        candidates = build_verified_tickets(list(anomalies.values()), notes, now=now)
        ops, suppressed = _plan_inbox_ops(candidates, state, now, cooldown_sec)
        append_jsonl_fsync(inbox_path, ops)
        state = replay_inbox_state(inbox + ops, notifications, log_dir=log_dir, max_retries=max_retries)

    if next_files != cursor_files:
        _write_cursor(cursor_path, next_files)
    try:
        email_state = _deliver_notifications(
            notif_path, state, cfg, max_retries, "SUPPRESSED_COOLDOWN" if suppressed else "NONE_SILENT",
        )
    finally:
        deleted, pruned_files = telemetry_store.prune_expired_events(
            log_dir, retention_days=retention_days,
            protected_event_ids=state["active_open_event_ids"], cursor_files=next_files,
        )
        if deleted:
            _write_cursor(cursor_path, pruned_files)

    result = {"new_events": len(batch), "anomalies": len(anomalies), "api_called": api_called, "email_state": email_state}
    if email_state != "NONE_SILENT":
        result.update(new_tickets=sum(op["op"] == "OPEN" for op in ops), retried_notifications=retry_count)
    return result


def run_once() -> dict:
    log_dir = telemetry_store.get_log_dir()
    telemetry_store.ensure_private_dir(log_dir)
    env_path = ensure_triage_env_template(get_config_dir())
    prefixes = ("TRIAGE_", "SMTP_", "ALERT_", "TELEMETRY_")
    cfg = {**load_env_file(env_path), **{k: v for k, v in os.environ.items() if k.startswith(prefixes)}}

    lock_path = os.path.join(log_dir, ".triage.lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run_locked(log_dir, cfg)


def manage_launchd(action: str, label: str, interval_sec: int, plist_dir: str, extra_env: dict[str, str],
                   *, script_entry: Optional[str] = None) -> dict:
    os.makedirs(plist_dir, exist_ok=True)
    plist_path = os.path.join(plist_dir, f"{label}.plist")
    uid = os.getuid()
    domain_target = f"gui/{uid}"
    service_target = f"{domain_target}/{label}"

    if action == "uninstall":
        subprocess.run(["launchctl", "bootout", service_target], capture_output=True)
        if os.path.exists(plist_path):
            os.remove(plist_path)
        return {"installed": False, "label": label}

    script_entry = script_entry or os.path.abspath(__file__)
    if action == "refresh":
        with open(plist_path, "rb") as stream:
            plist_data = plistlib.load(stream)
        argv = plist_data["ProgramArguments"]
        entries = [i for i, arg in enumerate(argv) if os.path.basename(arg) == "triage_mailer.py"]
        if len(entries) != 1:
            raise ValueError("Loaded timer must name one triage_mailer.py entry")
        argv[entries[0]] = script_entry
    else:
        interval = int(interval_sec)
        if interval <= 0:
            raise ValueError("Timer interval must be positive")
        plist_data = {
            "Label": label,
            "ProgramArguments": [sys.executable or "/usr/bin/python3", "-B", script_entry, "--run-once"],
            "StartInterval": interval,
            "RunAtLoad": True,
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", **extra_env},
        }
    pending = NamedTemporaryFile(dir=plist_dir, prefix=f".{label}.", delete=False)
    try:
        with pending as stream:
            plistlib.dump(plist_data, stream)
        os.replace(pending.name, plist_path)
    finally:
        if os.path.exists(pending.name):
            os.unlink(pending.name)

    subprocess.run(["launchctl", "bootout", service_target], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain_target, plist_path], check=True)
    chk = subprocess.run(["launchctl", "print", service_target], capture_output=True, text=True)
    if chk.returncode != 0:
        raise RuntimeError(f"launchd service failed verification: {chk.stderr}")
    return {"installed": True, "label": label, "plist": plist_path}


def main() -> None:
    ap = argparse.ArgumentParser()
    actions = ap.add_mutually_exclusive_group()
    actions.add_argument("--run-once", action="store_true")
    actions.add_argument("--install-timer", action="store_true")
    actions.add_argument("--refresh-timer", action="store_true")
    actions.add_argument("--uninstall-timer", action="store_true")
    ap.add_argument("--label", default=TRIAGE_TIMER_LAUNCHD_LABEL)
    ap.add_argument("--interval-sec", type=int, default=7200)
    ap.add_argument("--plist-dir", default=os.path.expanduser("~/Library/LaunchAgents"))
    ap.add_argument("--script-entry")
    args = ap.parse_args()

    extra_env = {}
    for k in ("CODEX_BLACKBOX_LOG_DIR", "CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_ALLOW_LOCAL_MOCK"):
        if os.environ.get(k):
            extra_env[k] = os.environ[k]

    if args.install_timer or args.refresh_timer:
        if args.install_timer:
            ensure_triage_env_template(get_config_dir())
        action = "install" if args.install_timer else "refresh"
        timer = manage_launchd(action, args.label, args.interval_sec, args.plist_dir, extra_env,
                               script_entry=args.script_entry)
        print(json.dumps(timer, indent=2))
    elif args.uninstall_timer:
        print(json.dumps(manage_launchd("uninstall", args.label, args.interval_sec, args.plist_dir, extra_env), indent=2))
    else:
        print(json.dumps(run_once(), indent=2))


if __name__ == "__main__":
    main()
