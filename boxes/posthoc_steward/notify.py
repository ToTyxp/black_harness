"""Send path-free reminders when a steward pass produces actionable results."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import email.message
import hashlib
import json
import os
from pathlib import Path
import smtplib
import ssl
import stat
from typing import Any
from uuid import uuid4

from .store import PatrolStoreError, StewardWorkspace, open_private_dir, write_atomic_text

DEFAULT_SMTP_TIMEOUT_SEC = 15


def load_smtp_config(config_dir: Path | None = None) -> dict[str, str]:
    cfg_root = Path(
        config_dir
        if config_dir is not None
        else os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or "~/.config/bbx-runtime"
    ).expanduser()
    env_file = cfg_root / "steward.env"
    parsed: dict[str, str] = {}
    if os.path.lexists(env_file):
        fd = os.open(env_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
    reports: list[dict[str, Any]],
    *,
    smtp_sender: Callable[[Mapping[str, str], str, str], None] | None = None,
) -> dict[str, Any]:
    written = sum(len(report.get("written_files", ())) for report in reports)
    dead = sum(len(report.get("dead_code", {}).get("new_regressions", ())) for report in reports)
    suggestions = [row for report in reports for row in report.get("prune_suggestions", ())]
    if not (written or dead or suggestions):
        return {"digest_path": None, "email_status": "NONE_SILENT"}

    counts = f"files={written} prune={len(suggestions)} dead={dead}"
    subject = f"[BBX Steward] {counts}"
    lines = [
        "# BBX Steward reminder", "", f"- Newly finalized files: {written}",
        f"- New dead-code regressions: {dead}", f"- Prune suggestions: {len(suggestions)}",
    ]
    # Model text can contain local paths or quote raw diagnostics. Email only stable suggestion IDs.
    for row in suggestions:
        digest = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:12]
        lines.append(f"  - Review suggestion {digest} in the local run result.")
    body = "\n".join(lines) + "\n"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"{stamp}-{uuid4().hex[:8]}.md"
    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir("digests", dir_fd=root_fd, create=True) as digest_fd:
            write_atomic_text(digest_fd, filename, body)
    result = {"digest_path": str(steward.root / "digests" / filename)}
    try:
        config = load_smtp_config()
        if not config.get("BBX_SMTP_HOST") or not config.get("BBX_SMTP_TO"):
            return {**result, "email_status": "SKIPPED_UNCONFIGURED"}
        (smtp_sender or send_stdlib_smtp_email)(config, subject, body)
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        return {**result, "email_status": "FAILED", "error": str(exc)[:200]}
    return {**result, "email_status": "SENT"}
