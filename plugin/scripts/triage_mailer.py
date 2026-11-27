#!/usr/bin/env python3
"""Role A: Scheduled incremental triage & crash-safe SMTP alerter.

A complete-line cursor and append-only journals support fingerprint deduplication,
SMTP crash recovery, and notification-derived cooldown. The API receives allowlisted
event metadata, and SMTP receives canonical ticket metadata.
"""

import argparse
from contextlib import contextmanager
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
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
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
    DEFAULT_SMTP_MODE,
    DEFAULT_SMTP_PORT,
    DEFAULT_TELEMETRY_RETENTION_DAYS,
    DEFAULT_TRIAGE_MODEL,
    TRIAGE_TIMER_LAUNCHD_LABEL,
    validate_launchd_label,
)
from guards.policy import workspace_config_dir  # noqa: E402


DEFAULT_COOLDOWN_SEC = DEFAULT_ALERT_COOLDOWN_SEC
DEFAULT_MAX_RETRIES = DEFAULT_ALERT_MAX_RETRIES
DEFAULT_RETENTION_DAYS = DEFAULT_TELEMETRY_RETENTION_DAYS
DEFAULT_TRIAGE_API_BASE = "https://api.openai.com/v1"
LOCAL_DIAGNOSTIC_GUIDANCE = "请在母仓会话中运行 resolve_ticket.py list 查看本机详细诊断并销账。"
CANONICAL_EMAIL_CODES = frozenset(
    telemetry_store.canonical_alert_code(component, anomaly_type)
    for component in telemetry_store.VALID_COMPONENTS
    for anomaly_type in telemetry_store.VALID_ANOMALY_TYPES
)
# Report the most severe delivery outcome across the run.
EMAIL_STATE_PRIORITY = {
    state: priority for priority, state in enumerate((
        "NONE_SILENT", "SUPPRESSED_COOLDOWN", "SKIPPED_UNCONFIGURED", "SENT",
        "FAILED_RETRYABLE", "DELIVERY_UNCERTAIN", "FAILED_EXHAUSTED",
    ))
}


def get_config_dir() -> str:
    return workspace_config_dir()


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


def load_triage_config(config_dir: str) -> dict[str, str]:
    """Read triage settings with process environment overrides."""
    env_path = os.path.join(config_dir, "triage.env")
    cfg = load_env_file(env_path) if os.path.isfile(env_path) else {"TRIAGE_API_BASE": DEFAULT_TRIAGE_API_BASE}
    prefixes = ("TRIAGE_", "SMTP_", "ALERT_", "TELEMETRY_")
    cfg.update({key: value for key, value in os.environ.items() if key.startswith(prefixes)})
    return cfg


def is_api_configured(cfg: dict[str, str]) -> bool:
    return all((cfg.get(key) or "").strip() for key in ("TRIAGE_API_BASE", "TRIAGE_API_KEY"))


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
                    f"TRIAGE_API_BASE={DEFAULT_TRIAGE_API_BASE}\n"
                    "TRIAGE_API_KEY=\n"
                    f"TRIAGE_MODEL={DEFAULT_TRIAGE_MODEL}\n"
                    "SMTP_HOST=\n"
                    f"SMTP_PORT={DEFAULT_SMTP_PORT}\n"
                    f"SMTP_MODE={DEFAULT_SMTP_MODE}\n"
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


def _smtp_endpoint(cfg: dict[str, str]) -> Optional[tuple[str, int, str, str]]:
    host = (cfg.get("SMTP_HOST") or "").strip()
    to_addr = (cfg.get("ALERT_TO_EMAIL") or "").strip()
    if not host or not to_addr:
        return None
    port = int(cfg.get("SMTP_PORT") or DEFAULT_SMTP_PORT)
    if not 1 <= port <= 65535:
        raise ValueError("SMTP_PORT must be between 1 and 65535.")
    mode = (cfg.get("SMTP_MODE") or DEFAULT_SMTP_MODE).strip().lower()
    if mode not in ("ssl", "starttls", "plain"):
        raise RuntimeError(f"Unsupported SMTP_MODE {mode!r}: must be 'ssl', 'starttls', or 'plain'.")
    allow_mock = os.environ.get("CODEX_BLACKBOX_ALLOW_LOCAL_MOCK") == "1"
    is_local = host in ("127.0.0.1", "localhost")
    if mode == "plain" and not (allow_mock and is_local):
        raise RuntimeError("Plaintext SMTP is prohibited outside localhost selftest.")
    return host, port, mode, to_addr


def validate_smtp_config(cfg: dict[str, str]) -> bool:
    """Validate the SMTP endpoint before journaling an attempt."""
    return _smtp_endpoint(cfg) is not None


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
        code = ticket.get("canonical_code")
        if not isinstance(code, str) or code not in CANONICAL_EMAIL_CODES:
            code = "ANOMALY_CLUSTER"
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


def send_alert_email_strict_metadata(
    tickets: list[dict], cfg: dict[str, str], *, is_reminder=False, _endpoint=None,
) -> str:
    """Deliver only canonical metadata and classify the SMTP outcome."""
    endpoint = _smtp_endpoint(cfg) if _endpoint is None else _endpoint
    if endpoint is None:
        return "SKIPPED_UNCONFIGURED"
    host, port, mode, to_addr = endpoint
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
    temporary = NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path) or ".", delete=False)
    try:
        with temporary as stream:
            stream.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def append_jsonl_fsync(path: str, records: list[dict]) -> None:
    telemetry_store.append_jsonl_records(path, records)


def load_jsonl(path: str) -> list[dict]:
    out = []
    try:
        with telemetry_store.open_regular(path) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    continue
                try:
                    row = json.loads(line.decode("utf-8", errors="replace"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except FileNotFoundError:
        return []
    return out


def read_incremental_complete_events(events_dir: str, cursor_files: dict[str, int]) -> tuple[list[dict], dict[str, int]]:
    new_cursor = dict(cursor_files)
    events: list[dict] = []
    for name, stream in telemetry_store.iter_event_files(events_dir):
        offset = new_cursor.get(name, 0)
        fd = stream.fileno()
        if (type(offset) is not int or offset < 0 or offset > os.fstat(fd).st_size
                or (offset and os.pread(fd, 1, offset - 1) != b"\n")):
            new_cursor[name] = offset = 0
        stream.seek(offset)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            new_cursor[name] = offset
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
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


def _replay_ticket_records(inbox_records) -> dict:
    active = {}
    ticket_event_ids = {}
    seen_event_ids: set[str] = set()
    for record in inbox_records:
        if not isinstance(record, dict) or not (tid := record.get("ticket_id")):
            continue
        op = record.get("op")
        if op == "RESOLVE":
            active.pop(tid, None)
            ticket_event_ids.pop(tid, None)
            continue
        if op not in ("OPEN", "UPDATE"):
            continue

        key = "event_ids" if op == "OPEN" else "added_event_ids"
        added = [str(eid) for eid in (record.get(key) or []) if eid is not None and str(eid)]
        seen_event_ids.update(added)
        if op == "OPEN":
            created_at = record.get("created_at") or ""
            first_seen_at = record.get("first_seen_at") or created_at
            active[tid] = {
                "ticket_id": tid,
                "canonical_code": record.get("canonical_code") or "",
                "severity": record.get("severity") or "MEDIUM",
                "fingerprint": record.get("fingerprint") or "",
                "event_ids": [],
                "first_seen_at": first_seen_at,
                "last_seen_at": record.get("last_seen_at") or first_seen_at,
                "created_at": created_at,
                **{field: list(record.get(field) or []) for field in ("components", "anomaly_types", "repo_hashes")},
                **{field: record.get(field) or "" for field in ("title_zh", "reason_zh", "suggestion_zh")},
                "pending_notifications": [],
            }
            ticket_event_ids[tid] = set()
        if tid not in active:
            continue

        ticket = active[tid]
        for eid in added:
            if eid not in ticket_event_ids[tid]:
                ticket_event_ids[tid].add(eid)
                ticket["event_ids"].append(eid)
        ticket["occurrence_count"] = len(ticket["event_ids"])
        if op == "UPDATE":
            first_seen = parse_utc_timestamp(record.get("first_seen_at"))
            current_first = parse_utc_timestamp(ticket["first_seen_at"])
            if first_seen is not None and (current_first is None or first_seen < current_first):
                ticket["first_seen_at"] = record["first_seen_at"]
            last_seen = parse_utc_timestamp(record.get("last_seen_at"))
            current_last = parse_utc_timestamp(ticket["last_seen_at"])
            if last_seen is not None and (current_last is None or last_seen > current_last):
                ticket["last_seen_at"] = record["last_seen_at"]
        if nid := record.get("notification_id"):
            ticket["pending_notifications"].append({
                "notification_id": nid,
                "kind": "initial" if op == "OPEN" else "reminder",
            })

    return {
        "active_tickets": active,
        "active_open_event_ids": {eid for ticket_ids in ticket_event_ids.values() for eid in ticket_ids},
        "active_by_fingerprint": {
            ticket["fingerprint"]: tid for tid, ticket in active.items() if ticket["fingerprint"]
        },
        "seen_event_ids": seen_event_ids,
    }


def replay_inbox_state(inbox_records, notif_records, *, max_retries=DEFAULT_MAX_RETRIES) -> dict:
    """Derive the active inbox and delivery state from the two append-only journals."""
    state = _replay_ticket_records(inbox_records)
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

    uncertain, exhausted = [], []
    retry_queue, exhaustable = [], []
    for nid, record in latest_notif.items():
        status = record.get("state")
        if status in ("PENDING", "DELIVERY_UNCERTAIN"):
            uncertain.append(record)
            if status == "PENDING":
                remember_delivery(associated_tids[nid], pending_at[nid])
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
    return {
        **state,
        "latest_notif": latest_notif,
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
            "first_seen_at": candidate["first_seen_at"],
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


def _deliver_notifications(notif_path, state, cfg, max_retries, email_state) -> tuple[str, int]:
    exhausted = []
    for nid in state["exhaustable_nids"]:
        latest = state["latest_notif"][nid]
        kind = latest.get("kind") or ("reminder" if nid.startswith("ntf_rem_") else "initial")
        exhausted.append(_notification_record(nid, "FAILED_EXHAUSTED", latest.get("ticket_ids") or [], kind))
    append_jsonl_fsync(notif_path, exhausted)
    outcomes = [email_state]
    if exhausted:
        outcomes.append("FAILED_EXHAUSTED")
    retried = 0
    queue = state["retry_queue"]
    endpoint = _smtp_endpoint(cfg) if queue else None
    if queue and endpoint is None:
        outcomes.append("SKIPPED_UNCONFIGURED")
        queue = []
    for item in queue:
        nid, tids, kind = item["notification_id"], item["ticket_ids"], item["kind"]
        append_jsonl_fsync(notif_path, [_notification_record(nid, "PENDING", tids, kind)])
        outcome = send_alert_email_strict_metadata(
            item["tickets"], cfg, is_reminder=kind == "reminder", _endpoint=endpoint,
        )
        if item["fail_count"]:
            retried += 1
        results = [_notification_record(nid, outcome, tids, kind)]
        if outcome == "FAILED_RETRYABLE" and item["fail_count"] + 1 >= max_retries:
            results.append(_notification_record(nid, "FAILED_EXHAUSTED", tids, kind))
        append_jsonl_fsync(notif_path, results)
        outcomes.append(results[-1]["state"])
    return max(outcomes, key=EMAIL_STATE_PRIORITY.__getitem__), retried


def _read_cursor(path) -> tuple[dict[str, int], bool]:
    try:
        with telemetry_store.open_regular(path) as fd, os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
            envelope = json.load(stream)
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError, RecursionError):
        return {}, True
    files = envelope.get("files") if isinstance(envelope, dict) else None
    if not isinstance(files, dict):
        return {}, True
    valid = {
        name: offset for name, offset in files.items()
        if name.endswith(".jsonl") and os.path.basename(name) == name and type(offset) is int and offset >= 0
    }
    return valid, len(valid) != len(files)


def _write_cursor(path, files):
    write_json_atomic(path, {"files": files, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()})


def _run_locked(log_dir, cfg):
    cursor_path = os.path.join(log_dir, "triage_cursor.json")
    inbox_path = os.path.join(log_dir, "inbox.jsonl")
    notif_path = os.path.join(log_dir, "notifications.jsonl")
    cooldown_sec = int(cfg.get("ALERT_COOLDOWN_SEC") or DEFAULT_COOLDOWN_SEC)
    max_retries = int(cfg.get("ALERT_MAX_RETRIES") or DEFAULT_MAX_RETRIES)
    retention_days = int(cfg.get("TELEMETRY_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    cursor_files, repair_cursor = _read_cursor(cursor_path)

    batch, next_files = read_incremental_complete_events(os.path.join(log_dir, "events"), cursor_files)
    inbox, notifications = load_jsonl(inbox_path), load_jsonl(notif_path)
    state = replay_inbox_state(inbox, notifications, max_retries=max_retries)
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
        if is_api_configured(cfg):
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
        state = replay_inbox_state(inbox + ops, notifications, max_retries=max_retries)

    if repair_cursor or next_files != cursor_files:
        _write_cursor(cursor_path, next_files)
    try:
        email_state, retry_count = _deliver_notifications(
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


@contextmanager
def triage_lock(log_dir):
    telemetry_store.ensure_private_dir(log_dir)
    lock_path = os.path.join(log_dir, ".triage.lock")
    with telemetry_store.open_regular(lock_path, os.O_CREAT | os.O_RDWR) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def run_once() -> dict:
    log_dir = telemetry_store.get_log_dir()
    config_dir = get_config_dir()
    ensure_triage_env_template(config_dir)
    cfg = load_triage_config(config_dir)

    with triage_lock(log_dir):
        return _run_locked(log_dir, cfg)


class LaunchdError(RuntimeError):
    """Launchd timer management could not proceed safely."""


def launchd_plist_path(label: str, plist_dir: Path, *, create_dir: bool = False) -> Path:
    try:
        validate_launchd_label(label)
    except ValueError as exc:
        raise LaunchdError(str(exc)) from exc

    try:
        agents_dir = plist_dir.expanduser().absolute()
        if ".." in agents_dir.parts:
            raise LaunchdError(f"LaunchAgents directory contains parent traversal: {agents_dir}")
        # Keep the final component unresolved so lstat can reject a symlink.
        agents_dir = agents_dir.parent.resolve() / agents_dir.name
    except LaunchdError:
        raise
    except (OSError, RuntimeError) as exc:
        raise LaunchdError(f"Cannot resolve LaunchAgents directory: {plist_dir}") from exc

    plist_path = agents_dir / f"{label}.plist"
    try:
        if create_dir:
            agents_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        directory_stat = agents_dir.lstat()
    except FileNotFoundError as exc:
        if not create_dir:
            return plist_path
        raise LaunchdError(f"Cannot open LaunchAgents directory: {agents_dir}") from exc
    except OSError as exc:
        raise LaunchdError(f"Cannot open LaunchAgents directory: {agents_dir}") from exc
    if (not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != os.getuid()
            or directory_stat.st_mode & 0o022):
        raise LaunchdError(f"LaunchAgents directory must be user-owned and protected: {agents_dir}")

    try:
        plist_stat = plist_path.lstat()
    except FileNotFoundError:
        return plist_path
    except OSError as exc:
        raise LaunchdError(f"Cannot open launchd plist: {plist_path}") from exc
    if not stat.S_ISREG(plist_stat.st_mode) or plist_stat.st_uid != os.getuid() or plist_stat.st_mode & 0o022:
        raise LaunchdError(f"Launchd plist must be a user-owned protected regular file: {plist_path}")
    return plist_path


def bootout_launchd_service(service_target: str, *, launchctl: str = "/bin/launchctl") -> None:
    try:
        bootout = subprocess.run([launchctl, "bootout", service_target], capture_output=True, text=True, timeout=10)
        for attempt in range(30):
            check = subprocess.run([launchctl, "print", service_target], capture_output=True, text=True, timeout=5)
            if check.returncode != 0:
                detail = check.stderr.strip()
                if bootout.returncode == 0 or any(
                    line.startswith(("Could not find service ", "Could not find domain "))
                    for line in detail.splitlines()
                ):
                    return
                raise LaunchdError(f"Cannot establish that {service_target} is unloaded: {detail}")
            if attempt < 29:
                time.sleep(0.1)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchdError(f"Cannot unload {service_target}: {exc}") from exc
    raise LaunchdError(f"Launchd service {service_target} is still loaded after bootout")


def manage_launchd(action: str, label: str, interval_sec: int, plist_dir: str, extra_env: dict[str, str],
                   *, script_entry: Optional[str] = None) -> dict:
    plist_path = launchd_plist_path(label, Path(plist_dir))
    uid = os.getuid()
    domain_target = f"gui/{uid}"
    service_target = f"{domain_target}/{label}"

    if action == "uninstall":
        bootout_launchd_service(service_target, launchctl="launchctl")
        plist_path.unlink(missing_ok=True)
        return {"installed": False, "label": label}

    script_entry = script_entry or os.path.abspath(__file__)
    if action == "refresh":
        with open(plist_path, "rb") as stream:
            plist_data = plistlib.load(stream)
        if plist_data.get("Label") != label:
            raise ValueError("Timer plist label must match the selected launchd service")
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
    bootout_launchd_service(service_target, launchctl="launchctl")
    plist_path = launchd_plist_path(label, plist_path.parent, create_dir=True)
    pending = NamedTemporaryFile(dir=plist_path.parent, prefix=f".{label}.", delete=False)
    try:
        with pending as stream:
            plistlib.dump(plist_data, stream)
        os.replace(pending.name, plist_path)
    finally:
        if os.path.exists(pending.name):
            os.unlink(pending.name)

    subprocess.run(["launchctl", "bootstrap", domain_target, str(plist_path)], check=True)
    chk = subprocess.run(["launchctl", "print", service_target], capture_output=True, text=True)
    if chk.returncode != 0:
        raise RuntimeError(f"launchd service failed verification: {chk.stderr}")
    return {"installed": True, "label": label, "plist": str(plist_path)}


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
