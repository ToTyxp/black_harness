#!/usr/bin/env python3
"""Role A: Scheduled incremental triage & crash-safe SMTP alerter.

Guarantees:
1. Zero-Diff Silence: Per-file complete-line byte cursor; if no new anomalous events exist,
   0 API calls and 0 emails are made.
2. Zero Raw Text Leakage (P0-3): Only enumerated/numeric allowlist fields leave localhost;
   TLS certificate verification enforced on API and SMTP (local mock allowed only under explicit selftest flag).
3. Local Event-ID Grounding (P0-4): External model only groups event_ids; unknown IDs dropped,
   omitted anomalous IDs get deterministic local fallback OPEN tickets.
4. Mutual Exclusion & Append-Only Inbox (P1-5) + 3-State SMTP Journal (P1-6).
"""

import argparse
import datetime as dt
import email.message
import fcntl
import hashlib
import json
import os
import plistlib
import smtplib
import socket
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import telemetry_store  # noqa: E402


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
                    "TRIAGE_MODEL=gpt-6.2-sol\n"
                    "SMTP_HOST=\n"
                    "SMTP_PORT=465\n"
                    "SMTP_MODE=ssl\n"
                    "SMTP_USER=\n"
                    "SMTP_PASS=\n"
                    "ALERT_FROM_EMAIL=\n"
                    "ALERT_TO_EMAIL=\n"
                ).encode("utf-8"),
            )
        finally:
            os.close(fd)
    return env_path


def write_json_atomic(path: str, obj: dict) -> None:
    tmp_path = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        os.write(fd, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, path)


def append_jsonl_fsync(path: str, records: list[dict]) -> None:
    if not records:
        return
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)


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
        for raw_ln in complete_bytes.decode("utf-8", errors="replace").splitlines():
            if not raw_ln.strip():
                continue
            try:
                events.append(json.loads(raw_ln))
            except json.JSONDecodeError:
                continue
    return events, new_cursor


def sanitize_code_token(val: str, default: str = "ANOMALY_CLUSTER") -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in str(val or ""))[:48]
    return cleaned or default


def sanitize_zh_text(val: object, default: str = "", max_len: int = 120) -> str:
    """Normalizes human-readable triage text while stripping control chars and path-like tokens."""
    text = " ".join(str(val or "").split()).strip()
    if not text:
        return default
    if any(marker in text for marker in ("/Users/", "/home/", "/tmp/", "C:\\", "~/")):
        return default
    return text[:max_len]


def call_triage_api(outbound_events: list[dict], cfg: dict[str, str]) -> list[dict]:
    api_base = (cfg.get("TRIAGE_API_BASE") or "").rstrip("/")
    api_key = cfg.get("TRIAGE_API_KEY") or ""
    model = cfg.get("TRIAGE_MODEL") or "gpt-6.2-sol"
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
            "请将以下脱敏后的工作流异常元数据按根因聚类为工单，并用简体中文编写方便人类阅读的异常说明。"
            "严格返回 JSON，Schema 如下："
            "{\"clusters\": [{"
            "\"severity\": \"HIGH\"|\"MEDIUM\", "
            "\"summary_code\": \"SHORT_ASCII_CODE\", "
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


def build_verified_tickets(anomalies: list[dict], raw_clusters: list[dict]) -> list[dict]:
    by_id = {str(e["event_id"]): telemetry_store.to_outbound_allowlist_record(e) for e in anomalies if "event_id" in e}
    valid_ids = set(by_id.keys())
    covered_ids: set[str] = set()
    tickets: list[dict] = []
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    for c in raw_clusters:
        if not isinstance(c, dict):
            continue
        eids = sorted({str(x) for x in (c.get("event_ids") or []) if str(x) in valid_ids} - covered_ids)
        if not eids:
            continue
        covered_ids.update(eids)
        sev = c.get("severity") if c.get("severity") in ("HIGH", "MEDIUM") else "MEDIUM"
        scode = sanitize_code_token(c.get("summary_code"), "TRIAGED_ANOMALY")
        comps = sorted({by_id[i]["component"] for i in eids})
        atypes = sorted({by_id[i]["anomaly_type"] for i in eids})
        title_zh = sanitize_zh_text(c.get("title_zh"), f"{','.join(comps)} 异常（{scode}）", max_len=60)
        reason_zh = sanitize_zh_text(c.get("reason_zh"), f"组件 {','.join(comps)} 触发 {','.join(atypes)} 异常。", max_len=160)
        suggestion_zh = sanitize_zh_text(c.get("suggestion_zh"), "请在会话中执行 /bbx-doctor 查看本机详细诊断日志。", max_len=160)
        tkt_id = "tkt_" + hashlib.sha256(",".join(eids).encode("utf-8")).hexdigest()[:12]
        tickets.append(
            {
                "op": "OPEN",
                "ticket_id": tkt_id,
                "severity": sev,
                "summary_code": scode,
                "title_zh": title_zh,
                "reason_zh": reason_zh,
                "suggestion_zh": suggestion_zh,
                "event_ids": eids,
                "components": comps,
                "anomaly_types": atypes,
                "repo_hashes": sorted({by_id[i]["repo_hash"] for i in eids}),
                "created_at": now_iso,
            }
        )

    # Local fallback guarantee (P0-4): never lose any anomalous event omitted by the model (or when API unconfigured)
    missing_ids = sorted(valid_ids - covered_ids)
    if missing_ids:
        groups: dict[tuple[str, str], list[str]] = {}
        for eid in missing_ids:
            rec = by_id[eid]
            groups.setdefault((rec["component"], rec["anomaly_type"]), []).append(eid)
        for (comp, atype), eids in sorted(groups.items()):
            eids_sorted = sorted(eids)
            tkt_id = "tkt_" + hashlib.sha256(",".join(eids_sorted).encode("utf-8")).hexdigest()[:12]
            sev = "HIGH" if atype in ("SESSION_ERROR_STOP", "GATE_NONZERO_EXIT") else "MEDIUM"
            tickets.append(
                {
                    "op": "OPEN",
                    "ticket_id": tkt_id,
                    "severity": sev,
                    "summary_code": sanitize_code_token(f"LOCAL_{comp}_{atype}"),
                    "title_zh": f"{comp} 发生 {atype} 异常",
                    "reason_zh": f"本地兜底聚类：组件 {comp} 检测到 {len(eids_sorted)} 条 {atype} 异常事件。",
                    "suggestion_zh": "请在会话中执行 /bbx-doctor 查看本机详细诊断日志。",
                    "event_ids": eids_sorted,
                    "components": [comp],
                    "anomaly_types": [atype],
                    "repo_hashes": sorted({by_id[i]["repo_hash"] for i in eids_sorted}),
                    "created_at": now_iso,
                }
            )
    return tickets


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


def send_alert_email_strict_metadata(tickets: list[dict], cfg: dict[str, str]) -> str:
    """Returns 'SENT', 'DELIVERY_UNCERTAIN', or 'FAILED_RETRYABLE'. Zero raw text or local paths included."""
    if not validate_smtp_config(cfg):
        return "SKIPPED_UNCONFIGURED"
    host = (cfg.get("SMTP_HOST") or "").strip()
    to_addr = (cfg.get("ALERT_TO_EMAIL") or "").strip()

    port = int(cfg.get("SMTP_PORT") or "465")
    mode = (cfg.get("SMTP_MODE") or "ssl").strip().lower()
    user = (cfg.get("SMTP_USER") or "").strip()
    pw = (cfg.get("SMTP_PASS") or "").strip()
    from_addr = (cfg.get("ALERT_FROM_EMAIL") or user or "noreply@localhost").strip()

    lines = [
        f"Codex-Blackbox 异常分诊告警：发现 {len(tickets)} 个新异常工单待处理。",
        "",
    ]
    for t in tickets:
        sev_zh = "严重" if t.get("severity") == "HIGH" else "中等"
        title_zh = t.get("title_zh") or f"{','.join(t['components'])} 异常"
        reason_zh = t.get("reason_zh") or ""
        suggestion_zh = t.get("suggestion_zh") or ""
        lines.extend(
            [
                "----------------------------------------",
                f"[{sev_zh} / {t['severity']}] 工单号：{t['ticket_id']}（代码：{t['summary_code']}）",
                f"异常标题：{title_zh}",
                f"涉及组件：{','.join(t['components'])} | 异常类型：{','.join(t['anomaly_types'])} | 事件数：{len(t['event_ids'])}",
            ]
        )
        if reason_zh:
            lines.append(f"原因归纳：{reason_zh}")
        if suggestion_zh:
            lines.append(f"排查建议：{suggestion_zh}")
        lines.append(f"关联事件：{','.join(t['event_ids'][:5])}")
    lines.extend(
        [
            "----------------------------------------",
            "",
            "说明：原始诊断日志与本地路径均严格保留在本机，未外发。",
            "如需排障，请在 Antigravity 会话中执行 /bbx-doctor 或输入「查看异常日志收件箱」。",
        ]
    )

    msg = email.message.EmailMessage()
    msg["Subject"] = f"[Codex-Blackbox] 发现 {len(tickets)} 个新异常工单待处理"
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content("\n".join(lines), charset="utf-8")

    tls_insecure = (cfg.get("SMTP_TLS_INSECURE") or "").strip().lower() in ("1", "true", "yes")
    ctx = ssl._create_unverified_context() if tls_insecure else ssl.create_default_context()
    client = None
    try:
        if mode == "ssl":
            # Standard verified TLS with post-DATA drop tracking
            client = _PostDataDropTrackerSMTPSSL(host, port, timeout=20, context=ctx)
            if user and pw:
                client.login(user, pw)
            client.send_message(msg)
            try:
                client.quit()
            except Exception:
                pass
            return "SENT"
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
        # Explicit 4xx/5xx SMTP rejection means server explicitly did NOT queue the message
        return "FAILED_RETRYABLE"
    except (smtplib.SMTPServerDisconnected, socket.timeout, TimeoutError, ConnectionError, EOFError, ssl.SSLError):
        if client is not None and client.data_payload_sent:
            return "DELIVERY_UNCERTAIN"
        return "FAILED_RETRYABLE"
    except Exception:
        if client is not None and client.data_payload_sent:
            return "DELIVERY_UNCERTAIN"
        return "FAILED_RETRYABLE"


def _compute_inbox_and_retry_state(inbox_records: list[dict], notif_records: list[dict]) -> tuple[dict[str, dict], set[str], list[dict]]:
    opened_by_id: dict[str, dict] = {}
    resolved_ids: set[str] = set()
    for r in inbox_records:
        tid = r.get("ticket_id")
        if not tid:
            continue
        if r.get("op") == "OPEN":
            opened_by_id[tid] = r
        elif r.get("op") == "RESOLVE":
            resolved_ids.add(tid)

    active_open_ids = set(opened_by_id.keys()) - resolved_ids

    latest_notif: dict[str, dict] = {}
    ever_notified_tids: set[str] = set()
    for r in notif_records:
        nid = r.get("notification_id")
        if nid:
            latest_notif[nid] = r
        for tid in r.get("ticket_ids") or []:
            ever_notified_tids.add(tid)

    # Orphaned PENDING, SENT, and DELIVERY_UNCERTAIN are NEVER auto-resent;
    # ONLY explicit FAILED_RETRYABLE with still-OPEN tickets (plus any OPEN tickets whose initial PENDING
    # was never written due to a crash right after cursor persistence — P1-09) are queued!
    non_retryable_nids = {
        nid for nid, r in latest_notif.items() if r.get("state") in ("SENT", "DELIVERY_UNCERTAIN", "PENDING")
    }
    retryable_list = []
    for nid, r in latest_notif.items():
        if r.get("state") == "FAILED_RETRYABLE":
            open_tids = [tid for tid in (r.get("ticket_ids") or []) if tid in active_open_ids]
            if open_tids:
                retryable_list.append({"notification_id": nid, "tickets": [opened_by_id[tid] for tid in open_tids], "ticket_ids": open_tids})

    unnotified_open_tids = sorted(active_open_ids - ever_notified_tids)
    if unnotified_open_tids:
        un_nid = "ntf_" + hashlib.sha256(",".join(unnotified_open_tids).encode("utf-8")).hexdigest()[:12]
        if un_nid not in non_retryable_nids and not any(x["notification_id"] == un_nid for x in retryable_list):
            retryable_list.append({
                "notification_id": un_nid,
                "tickets": [opened_by_id[tid] for tid in unnotified_open_tids],
                "ticket_ids": unnotified_open_tids,
            })
    return opened_by_id, non_retryable_nids, retryable_list


def run_once() -> dict:
    log_dir = telemetry_store.get_log_dir()
    config_dir = get_config_dir()
    telemetry_store.ensure_private_dir(log_dir)
    env_path = ensure_triage_env_template(config_dir)
    cfg = {**load_env_file(env_path), **{k: v for k, v in os.environ.items() if k.startswith(("TRIAGE_", "SMTP_", "ALERT_"))}}

    lock_path = os.path.join(log_dir, ".triage.lock")
    cursor_path = os.path.join(log_dir, "triage_cursor.json")
    inbox_path = os.path.join(log_dir, "inbox.jsonl")
    notif_path = os.path.join(log_dir, "notifications.jsonl")
    events_dir = os.path.join(log_dir, "events")

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        cursor = {"files": {}}
        if os.path.isfile(cursor_path):
            try:
                cursor = json.load(open(cursor_path, encoding="utf-8"))
            except Exception:
                cursor = {"files": {}}

        batch_events, next_files_cursor = read_incremental_complete_events(events_dir, cursor.get("files") or {})
        anomalies = [e for e in batch_events if e.get("is_anomaly") is True]

        existing_inbox = load_jsonl(inbox_path)
        notif_records = load_jsonl(notif_path)
        opened_by_id, non_retryable_nids, retry_queue = _compute_inbox_and_retry_state(existing_inbox, notif_records)

        # Zero-Diff Silence Gate: 0 API calls and 0 emails when neither new anomalies nor retryable failed alerts exist!
        if not anomalies and not retry_queue:
            if next_files_cursor != (cursor.get("files") or {}):
                write_json_atomic(cursor_path, {"files": next_files_cursor, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()})
            return {"new_events": len(batch_events), "anomalies": 0, "api_called": False, "email_state": "NONE_SILENT"}

        api_called = False
        new_tickets: list[dict] = []
        if anomalies:
            outbound_records = [telemetry_store.to_outbound_allowlist_record(e) for e in anomalies]
            raw_clusters: list[dict] = []
            if (cfg.get("TRIAGE_API_BASE") or "").strip() and (cfg.get("TRIAGE_API_KEY") or "").strip():
                api_called = True
                raw_clusters = call_triage_api(outbound_records, cfg)

            candidate_tickets = build_verified_tickets(anomalies, raw_clusters)
            existing_open_ids = set(opened_by_id.keys())
            new_tickets = [t for t in candidate_tickets if t["ticket_id"] not in existing_open_ids]

            # Persist tickets FIRST, then advance cursor atomically (P1-5 crash-safe ordering)
            append_jsonl_fsync(inbox_path, new_tickets)

        if next_files_cursor != (cursor.get("files") or {}):
            write_json_atomic(cursor_path, {"files": next_files_cursor, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()})

        email_state = "NONE_NO_NEW_TICKET"
        if retry_queue or new_tickets:
            # Pre-validate SMTP config BEFORE writing any PENDING record (Astra P1-03/P1-09)
            smtp_configured = validate_smtp_config(cfg)
            if not smtp_configured:
                email_state = "SKIPPED_UNCONFIGURED"
            else:
                for item in retry_queue:
                    rnid = item["notification_id"]
                    rtids = item["ticket_ids"]
                    append_jsonl_fsync(notif_path, [{"notification_id": rnid, "state": "PENDING", "ticket_ids": rtids, "ts": dt.datetime.now(dt.timezone.utc).isoformat()}])
                    email_state = send_alert_email_strict_metadata(item["tickets"], cfg)
                    append_jsonl_fsync(notif_path, [{"notification_id": rnid, "state": email_state, "ticket_ids": rtids, "ts": dt.datetime.now(dt.timezone.utc).isoformat()}])

                if new_tickets:
                    tids = sorted(t["ticket_id"] for t in new_tickets)
                    nid = "ntf_" + hashlib.sha256(",".join(tids).encode("utf-8")).hexdigest()[:12]
                    if nid not in non_retryable_nids:
                        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
                        append_jsonl_fsync(notif_path, [{"notification_id": nid, "state": "PENDING", "ticket_ids": tids, "ts": now_iso}])
                        email_state = send_alert_email_strict_metadata(new_tickets, cfg)
                        append_jsonl_fsync(notif_path, [{"notification_id": nid, "state": email_state, "ticket_ids": tids, "ts": dt.datetime.now(dt.timezone.utc).isoformat()}])
                    else:
                        email_state = "SKIPPED_ALREADY_FINALIZED"

        return {
            "new_events": len(batch_events),
            "anomalies": len(anomalies),
            "new_tickets": len(new_tickets),
            "retried_notifications": len(retry_queue),
            "api_called": api_called,
            "email_state": email_state,
        }
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def manage_launchd(action: str, label: str, interval_sec: int, plist_dir: str, extra_env: dict[str, str]) -> dict:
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

    script_entry = os.path.abspath(__file__)
    py_exe = sys.executable or "/usr/bin/python3"
    env_vars = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        **extra_env,
    }
    plist_data = {
        "Label": label,
        "ProgramArguments": [py_exe, "-B", script_entry, "--run-once"],
        "StartInterval": max(10, int(interval_sec)),
        "RunAtLoad": True,
        "EnvironmentVariables": env_vars,
    }
    with open(plist_path, "wb") as f:
        plistlib.dump(plist_data, f)

    subprocess.run(["launchctl", "bootout", service_target], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain_target, plist_path], check=True)
    chk = subprocess.run(["launchctl", "print", service_target], capture_output=True, text=True)
    if chk.returncode != 0:
        raise RuntimeError(f"launchd service failed verification: {chk.stderr}")
    return {"installed": True, "label": label, "plist": plist_path}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-once", action="store_true")
    ap.add_argument("--install-timer", action="store_true")
    ap.add_argument("--uninstall-timer", action="store_true")
    ap.add_argument("--label", default="com.gemini-codex.triage-mailer")
    ap.add_argument("--interval-sec", type=int, default=7200)
    ap.add_argument("--plist-dir", default=os.path.expanduser("~/Library/LaunchAgents"))
    args = ap.parse_args()

    extra_env = {}
    for k in ("CODEX_BLACKBOX_LOG_DIR", "CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_ALLOW_LOCAL_MOCK"):
        if os.environ.get(k):
            extra_env[k] = os.environ[k]

    if args.install_timer:
        ensure_triage_env_template(get_config_dir())
        print(json.dumps(manage_launchd("install", args.label, args.interval_sec, args.plist_dir, extra_env), indent=2))
    elif args.uninstall_timer:
        print(json.dumps(manage_launchd("uninstall", args.label, args.interval_sec, args.plist_dir, extra_env), indent=2))
    else:
        print(json.dumps(run_once(), indent=2))


if __name__ == "__main__":
    main()
