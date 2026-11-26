import datetime as dt
import email
import email.policy
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import smtplib
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import deque
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path[:0] = [str(PLUGIN / "scripts"), str(PLUGIN / "runtime")]

import bbx_hook_events
from guards.defaults import DEFAULT_SMTP_MODE, DEFAULT_SMTP_PORT
import telemetry_store as store
import triage_mailer as mailer

UTC = dt.timezone.utc
REPO_A, REPO_B = "repo_" + "a" * 12, "repo_" + "b" * 12
RAW_SECRET = "raw-service-credential"
RAW_PATH = "/var/log/service.log"


class MockProtocols:
    """Talk to local SMTP and HTTP handlers over connected Unix sockets."""

    def __init__(self, test):
        self.messages, self.requests, self.clusters = [], [], []
        self.smtp_results = deque()
        test.enterContext(mock.patch.object(smtplib.SMTP, "_get_socket", lambda *_: self.connect(self.smtp)))
        test.enterContext(mock.patch.object(http.client.HTTPConnection, "connect", lambda conn: self.http_connect(conn)))
        self.add_cleanup = test.addCleanup

    def connect(self, handle):
        client, server = socket.socketpair()
        client.settimeout(5)
        server.settimeout(5)

        def serve():
            with server:
                handle(server)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.add_cleanup(thread.join, 5)
        return client

    def smtp(self, conn):
        conn.sendall(b"220 mock ready\r\n")
        with conn.makefile("rb") as stream:
            for line in stream:
                command = line.split()[0].upper()
                if command == b"QUIT":
                    conn.sendall(b"221 closing\r\n")
                    return
                if command != b"DATA":
                    conn.sendall(b"250 OK\r\n")
                    continue
                conn.sendall(b"354 send data\r\n")
                parts = []
                for part in stream:
                    if part == b".\r\n":
                        break
                    parts.append(part[1:] if part.startswith(b"..") else part)
                self.messages.append(email.message_from_bytes(b"".join(parts), policy=email.policy.default))
                result = self.smtp_results.popleft() if self.smtp_results else 250
                if result is None:
                    return
                conn.sendall(f"{result} mock outcome\r\n".encode("ascii"))

    def http_connect(self, connection):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.server.requests.append(json.loads(request["messages"][1]["content"]))
                payload = json.dumps({"choices": [{"message": {
                    "content": json.dumps({"clusters": self.server.clusters}),
                }}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_):
                pass

        connection.sock = self.connect(lambda conn: Handler(conn, ("localhost", 0), self))


class AlertNormalizationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.logs = self.root / "logs"
        self.config = self.root / "config"
        self.events_dir = self.logs / "events"
        self.events_dir.mkdir(parents=True)
        self.inbox_path = self.logs / "inbox.jsonl"
        self.notif_path = self.logs / "notifications.jsonl"
        self.cursor_path = self.logs / "triage_cursor.json"
        self.now = dt.datetime.now(UTC)
        self.today = self.now.date()
        self.enterContext(mock.patch.dict(os.environ, {
            "CODEX_BLACKBOX_LOG_DIR": str(self.logs),
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.config),
            "CODEX_BLACKBOX_ALLOW_LOCAL_MOCK": "1",
        }, clear=True))

    def protocols(self, *, http=False):
        os.environ.update(SMTP_HOST="localhost", SMTP_MODE="plain", ALERT_TO_EMAIL="alerts@example.test")
        if http:
            os.environ.update(TRIAGE_API_BASE="http://localhost/v1", TRIAGE_API_KEY="mock-key")
        return MockProtocols(self)

    def event(self, serial, *, repo=REPO_A, action="run_command", atype="GATE_NONZERO_EXIT", anomaly=True):
        return {
            "event_id": f"evt_{self.today:%Y%m%d}_{serial:012x}",
            "ts": (self.now + dt.timedelta(microseconds=serial)).isoformat(),
            "ts_minute": self.now.strftime("%Y-%m-%dT%H:%MZ"),
            "repo_hash": repo,
            "component": "codex_net_gateway",
            "action": action,
            "exit_code": 1,
            "anomaly_type": atype,
            "is_anomaly": anomaly,
            "local_only": {"raw_diag": f"{RAW_PATH}\u2028{RAW_SECRET}", "workspace": str(self.root)},
        }

    def append_events(self, *events, day=None):
        target = self.events_dir / f"{day or self.today}.jsonl"
        mailer.append_jsonl_fsync(target, list(events))
        return target

    def inbox(self):
        return mailer.load_jsonl(self.inbox_path)

    def notifications(self):
        return mailer.load_jsonl(self.notif_path)

    def replace_notifications(self, records):
        self.notif_path.unlink()
        mailer.append_jsonl_fsync(self.notif_path, records)

    def age_notifications(self, hours):
        ts = (self.now - dt.timedelta(hours=hours)).isoformat()
        self.replace_notifications([dict(row, ts=ts) for row in self.notifications()])

    def replay(self):
        return mailer.replay_inbox_state(self.inbox(), self.notifications(), log_dir=self.logs)

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(PLUGIN / "scripts/resolve_ticket.py"), *args],
            capture_output=True, text=True, check=True,
        )
        return json.loads(result.stdout)

    def test_telemetry_replaces_incomplete_tail_and_retries_short_writes(self):
        first = self.event(1)
        event_file = self.append_events(first)
        with event_file.open("ab") as stream:
            stream.write(b'{"partial":"' + b"x" * (70 * 1024))

        write = os.write
        with mock.patch.object(store.os, "write", side_effect=lambda fd, data: write(fd, data[:11])) as short_write:
            event_id = store.append_event(component="worktree", action="child_merge", exit_code=0,
                                          is_anomaly=False, raw_diag="合流诊断")
        self.assertGreater(short_write.call_count, 1)
        previous, appended = mailer.load_jsonl(event_file)
        self.assertEqual(previous, first)
        self.assertEqual(appended["event_id"], event_id)
        self.assertEqual(appended["local_only"]["raw_diag"], "合流诊断")

    def test_telemetry_rejects_symlinked_and_nonregular_event_paths(self):
        args = dict(component="worktree", action="child_merge", exit_code=0, is_anomaly=False)
        source = self.event(1)
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / f"{self.today}.jsonl"
        mailer.append_jsonl_fsync(target, [source])
        saved = target.read_bytes()
        event_file = self.events_dir / target.name
        event_file.symlink_to(target)
        with self.assertRaises(OSError):
            store.append_event(**args)
        self.assertEqual(store.lookup_local_events({source["event_id"]}), {})
        self.assertEqual(target.read_bytes(), saved)

        event_file.unlink()
        os.mkfifo(event_file)
        with self.assertRaises(OSError):
            store.append_event(**args)
        self.assertEqual(store.lookup_local_events({source["event_id"]}), {})
        event_file.unlink()

        lock = self.logs / ".events.lock"
        lock.unlink()
        lock.symlink_to(target)
        with self.assertRaises(OSError):
            store.append_event(**args)
        self.assertEqual(target.read_bytes(), saved)
        lock.unlink()

        self.events_dir.rmdir()
        self.events_dir.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            store.append_event(**args)
        self.assertEqual(store.lookup_local_events({source["event_id"]}), {})
        self.assertEqual(target.read_bytes(), saved)

    def test_empty_local_lookup_does_not_scan_event_files(self):
        with mock.patch.object(store, "_event_files") as files:
            self.assertEqual(store.lookup_local_events(set()), {})
        files.assert_not_called()

    def test_fingerprint_and_cooldown_updates(self):
        wire = self.protocols()
        first, second, third = (self.event(i) for i in range(1, 4))
        fingerprint = store.alert_fingerprint(first)
        digest = hashlib.sha256(f"{REPO_A}|codex_net_gateway|run_command|GATE_NONZERO_EXIT".encode()).hexdigest()
        self.assertEqual(fingerprint, "fp_" + digest[:16])
        self.assertEqual(store.alert_fingerprint(second), fingerprint)
        for edit in (
            {"repo_hash": REPO_B}, {"component": "worktree"},
            {"action": "stage_agile"}, {"anomaly_type": "TOOL_EXEC_ERROR"},
        ):
            self.assertNotEqual(store.alert_fingerprint({**first, **edit}), fingerprint)

        self.append_events(first, second, first)
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        opened, = self.inbox()
        self.assertEqual(opened["fingerprint"], fingerprint)
        self.assertEqual(opened["occurrence_count"], 2)
        self.assertEqual(opened["canonical_code"], "CODEX_NET_GATEWAY__GATE_NONZERO_EXIT")
        self.assertEqual(opened["severity"], "HIGH")
        self.assertNotIn("summary_code", opened)
        self.assertNotIn("last_notified_at", opened)
        initial = hashlib.sha256(opened["ticket_id"].encode()).hexdigest()[:12]
        self.assertEqual(opened["notification_id"], "ntf_" + initial)

        self.append_events(third, second)
        self.assertEqual(mailer.run_once()["email_state"], "SUPPRESSED_COOLDOWN")
        _, update = self.inbox()
        self.assertEqual((update["op"], update["occurrence_count"]), ("UPDATE", 3))
        self.assertEqual(update["added_event_ids"], [third["event_id"]])
        self.assertNotIn("notification_id", update)
        self.assertNotIn("last_notified_at", update)
        self.assertEqual(len(wire.messages), 1)

    def test_reminder_survives_crash_after_cursor_persistence(self):
        wire = self.protocols()
        self.append_events(self.event(1))
        mailer.run_once()
        self.age_notifications(25)
        event = self.event(2)
        event_file = self.append_events(event)
        with mock.patch.object(mailer, "_deliver_notifications", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                mailer.run_once()
        opened, update = self.inbox()
        reminder_digest = hashlib.sha256(f"{opened['ticket_id']}:{event['event_id']}".encode()).hexdigest()[:12]
        self.assertEqual(update["notification_id"], "ntf_rem_" + reminder_digest)
        self.assertEqual(json.loads(self.cursor_path.read_text())["files"][event_file.name], event_file.stat().st_size)
        self.assertEqual({r["notification_id"] for r in self.notifications()}, {opened["notification_id"]})
        result = mailer.run_once()
        self.assertEqual((result["anomalies"], result["email_state"]), (0, "SENT"))
        self.assertEqual(result["retried_notifications"], 0)
        self.assertEqual(self.notifications()[-1]["notification_id"], update["notification_id"])
        self.assertEqual(self.notifications()[-1]["kind"], "reminder")
        self.assertIn("提醒", wire.messages[-1]["Subject"])
        self.assertIn("事件数：2", wire.messages[-1].get_content())
        self.assertEqual(mailer.run_once()["email_state"], "NONE_SILENT")
        self.assertEqual(len(wire.messages), 2)

    def test_uncertain_cooldown_is_anchored_at_pending_and_not_retried(self):
        wire = self.protocols()
        wire.smtp_results.append(None)
        self.append_events(self.event(1))
        self.assertEqual(mailer.run_once()["email_state"], "DELIVERY_UNCERTAIN")
        opened, = self.inbox()
        pending, uncertain = self.notifications()
        pending["ts"] = (self.now - dt.timedelta(hours=25)).isoformat()
        uncertain["ts"] = (self.now - dt.timedelta(hours=1)).isoformat()
        self.replace_notifications([pending, uncertain])
        state = self.replay()
        self.assertEqual(state["last_notified_at"][opened["ticket_id"]], pending["ts"])
        self.assertEqual(state["retry_queue"], [])
        self.assertEqual(state["uncertain_notifications"], [uncertain])
        self.assertEqual(mailer.run_once()["email_state"], "NONE_SILENT")
        self.append_events(self.event(2))
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        self.assertEqual(len(wire.messages), 2)
        self.assertNotEqual(self.notifications()[-1]["notification_id"], opened["notification_id"])

    def test_failed_reminder_reuses_notification_and_updates_its_snapshot(self):
        wire = self.protocols()
        wire.smtp_results.extend([250, 451, 250])
        self.append_events(self.event(1))
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        with mock.patch.dict(os.environ, {"ALERT_COOLDOWN_SEC": "0"}):
            self.append_events(self.event(2))
            self.assertEqual(mailer.run_once()["email_state"], "FAILED_RETRYABLE")
        reminder_id = self.inbox()[-1]["notification_id"]
        self.append_events(self.event(3))
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        self.assertNotIn("notification_id", self.inbox()[-1])
        reminder = [r for r in self.notifications() if r["notification_id"] == reminder_id]
        self.assertEqual([r["state"] for r in reminder], ["PENDING", "FAILED_RETRYABLE", "PENDING", "SENT"])
        self.assertTrue(all(r["kind"] == "reminder" for r in reminder))
        self.assertIn("提醒", wire.messages[-1]["Subject"])
        self.assertIn("事件数：3", wire.messages[-1].get_content())

    def test_replay_uses_chronological_utc_max_and_orphaned_pending(self):
        tid = "tkt_a"
        opened = {"op": "OPEN", "ticket_id": tid, "last_notified_at": "2100-01-01T00:00:00Z"}
        rows = [
            {"state": "SENT", "notification_id": "ntf_1", "ts": "2025-01-01T12:00:00Z"},
            {"state": "SENT", "notification_id": "ntf_2", "ts": "2025-01-01T15:00:00+05:00"},
            {"state": "DELIVERY_UNCERTAIN", "notification_id": "ntf_3", "ts": "2025-01-01T11:00:00Z"},
            {"state": "PENDING", "notification_id": "ntf_4", "ts": "2025-01-01T09:00:00-05:00"},
        ]
        rows = [{**row, "ticket_ids": [tid]} for row in rows]
        result = mailer.replay_inbox_state([opened], rows)
        self.assertEqual(result["last_notified_at"], {tid: "2025-01-01T14:00:00+00:00"})
        self.assertEqual(result["terminated_nids"], {r["notification_id"] for r in rows})
        self.assertEqual(result["uncertain_notifications"], rows[-2:])
        self.assertFalse(result["retry_queue"])
        self.assertEqual(opened["last_notified_at"], "2100-01-01T00:00:00Z")

    def test_interrupted_pending_delivery_is_visible_in_role_b(self):
        wire = self.protocols()
        self.append_events(self.event(1))
        with mock.patch.object(mailer, "send_alert_email_strict_metadata", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                mailer.run_once()

        pending, = self.notifications()
        self.assertEqual(pending["state"], "PENDING")
        self.assertEqual(self.cli("list")["uncertain_notifications"], [pending])
        self.assertEqual(mailer.run_once()["email_state"], "NONE_SILENT")
        self.append_events(self.event(2))
        self.assertEqual(mailer.run_once()["email_state"], "SUPPRESSED_COOLDOWN")
        self.assertEqual(wire.messages, [])

    def test_older_event_updates_first_seen_without_regressing_last_seen(self):
        initial = self.event(1)
        self.append_events(initial)
        mailer.run_once()
        older = dict(self.event(2), ts=(self.now - dt.timedelta(days=1)).isoformat())
        latest = self.event(3)
        self.append_events(older, latest)
        mailer.run_once()
        self.append_events(dict(self.event(4), ts=(self.now - dt.timedelta(hours=3)).isoformat()))
        mailer.run_once()

        _, update, _ = self.inbox()
        self.assertEqual(update["first_seen_at"], older["ts"])
        ticket, = self.cli("list")["open_tickets"]
        self.assertEqual(ticket["first_seen_at"], older["ts"])
        self.assertEqual(ticket["last_seen_at"], latest["ts"])
        self.assertEqual(ticket["occurrence_count"], 4)

    def test_corrupt_cursor_rewinds_and_preserves_inbox_deduplication(self):
        event_file = self.append_events(self.event(1))
        other = self.append_events(self.event(2, anomaly=False), day=self.today - dt.timedelta(days=1))
        self.protocols()
        mailer.run_once()
        self.append_events(self.event(3))

        for saved, new_events, anomalies in (
            ("{", 3, 1),
            (json.dumps({"files": ["invalid"]}), 3, 0),
            *[(json.dumps({"files": {event_file.name: offset, other.name: other.stat().st_size}}), 2, 0)
              for offset in (None, "invalid", False, -1, 1, event_file.stat().st_size + 1)],
        ):
            with self.subTest(saved=saved):
                self.cursor_path.write_text(saved)
                result = mailer.run_once()
                self.assertEqual(result["new_events"], new_events)
                self.assertEqual(result["anomalies"], anomalies)
                self.assertEqual(json.loads(self.cursor_path.read_text())["files"], {
                    event_file.name: event_file.stat().st_size, other.name: other.stat().st_size,
                })
        self.assertEqual([row["op"] for row in self.inbox()], ["OPEN", "UPDATE"])

    def test_cursor_rescan_after_updates_and_resolution(self):
        wire = self.protocols(http=True)
        self.append_events(self.event(1))
        mailer.run_once()
        self.append_events(self.event(2))
        self.assertEqual(mailer.run_once()["email_state"], "SUPPRESSED_COOLDOWN")

        def rewind():
            mailer.write_json_atomic(self.cursor_path, {"files": {}})
            result = mailer.run_once()
            self.assertGreater(result["new_events"], 0)
            self.assertEqual((result["anomalies"], result["email_state"], result["api_called"]), (0, "NONE_SILENT", False))

        rewind()
        opened, _ = self.inbox()
        self.assertEqual(self.replay()["active_tickets"][opened["ticket_id"]]["occurrence_count"], 2)
        resolved = self.cli("resolve", "--ticket-id", opened["ticket_id"], "--commit", "fixed")
        self.assertEqual((resolved["op"], resolved["resolved_by_commit"]), ("RESOLVE", "fixed"))
        rewind()
        self.assertFalse(self.replay()["active_tickets"])
        self.assertEqual(len(wire.messages), 1)
        with self.inbox_path.open("ab") as stream:
            stream.write(b'{"op": "OPEN", "ticket_id":')
        self.append_events(self.event(3))
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        self.assertEqual(len(wire.messages), 2)
        self.assertNotEqual(self.inbox()[-1]["ticket_id"], opened["ticket_id"])

    def test_legacy_recovery_preserves_repo_and_action_fingerprints(self):
        old_events = [self.event(1), self.event(2, repo=REPO_B), self.event(3, action="stage_agile")]
        old_events[0]["event_id"] = "evt_20261117_dayone000001"
        self.append_events(*old_events)
        legacy = {
            "op": "OPEN", "ticket_id": "tkt_bbbbbbbbbbbb", "summary_code": "LEGACY",
            "event_ids": [e["event_id"] for e in old_events], "anomaly_types": ["GATE_NONZERO_EXIT"],
        }
        missing = dict(legacy, ticket_id="tkt_cccccccccccc", event_ids=["missing"])
        mailer.append_jsonl_fsync(self.inbox_path, [legacy, missing])
        mailer.append_jsonl_fsync(self.notif_path, [{
            "notification_id": "ntf_bbbbbbbbbbbb", "state": "SENT", "ticket_ids": [legacy["ticket_id"]], "ts": self.now.isoformat(),
        }])
        state = self.replay()
        fingerprints = {store.alert_fingerprint(e) for e in old_events}
        self.assertEqual(len(fingerprints), 3)
        self.assertEqual(state["active_by_fingerprint"], dict.fromkeys(fingerprints, legacy["ticket_id"]))
        self.assertEqual(state["active_tickets"][legacy["ticket_id"]]["fingerprint"], "")
        self.assertEqual(state["active_tickets"][missing["ticket_id"]]["fingerprints"], set())
        self.assertEqual(self.cli("resolve", "--ticket-id", missing["ticket_id"])["ticket_id"], missing["ticket_id"])
        self.append_events(self.event(4, repo=REPO_B))
        self.assertEqual(mailer.run_once()["email_state"], "SUPPRESSED_COOLDOWN")
        self.assertEqual(self.inbox()[-1]["occurrence_count"], 4)
        self.assertEqual(self.inbox()[-1]["ticket_id"], legacy["ticket_id"])
        self.assertEqual(self.cli("resolve", "--fingerprint", store.alert_fingerprint(old_events[1]))["resolved_count"], 1)

    def test_smtp_451_is_exhausted_at_default_cap(self):
        wire = self.protocols()
        wire.smtp_results.extend([451] * 5)
        self.append_events(self.event(1))
        states = [mailer.run_once()["email_state"] for _ in range(6)]
        self.assertEqual(states, ["FAILED_RETRYABLE"] * 4 + ["FAILED_EXHAUSTED", "NONE_SILENT"])
        self.assertEqual(len(wire.messages), 5)
        self.assertEqual([r["state"] for r in self.notifications()], ["PENDING", "FAILED_RETRYABLE"] * 5 + ["FAILED_EXHAUSTED"])
        self.assertEqual(len(self.replay()["exhausted_notifications"]), 1)
        template = mailer.load_env_file(str(self.config / "triage.env"))
        self.assertEqual({k: template[k] for k in ("ALERT_COOLDOWN_SEC", "ALERT_MAX_RETRIES", "TELEMETRY_RETENTION_DAYS")}, {
            "ALERT_COOLDOWN_SEC": "86400", "ALERT_MAX_RETRIES": "5", "TELEMETRY_RETENTION_DAYS": "30",
        })
        self.assertEqual((template["SMTP_PORT"], template["SMTP_MODE"]), (str(DEFAULT_SMTP_PORT), DEFAULT_SMTP_MODE))

    def test_delivery_rollup_reports_failure_and_counts_only_attempted_retries(self):
        wire = self.protocols()
        wire.smtp_results.extend([451, 250])
        self.append_events(self.event(1), self.event(2, repo=REPO_B))
        result = mailer.run_once()
        self.assertEqual((result["email_state"], result["retried_notifications"]), ("FAILED_RETRYABLE", 0))

        with mock.patch.dict(os.environ, {"SMTP_HOST": ""}):
            result = mailer.run_once()
        self.assertEqual((result["email_state"], result["retried_notifications"]), ("SKIPPED_UNCONFIGURED", 0))
        self.assertEqual(len(wire.messages), 2)

        self.append_events(self.event(3, action="child_merge"))
        wire.smtp_results.extend([None, 250])
        result = mailer.run_once()
        self.assertEqual((result["email_state"], result["retried_notifications"]), ("DELIVERY_UNCERTAIN", 1))
        self.assertEqual([r["state"] for r in self.notifications()[-4:]], [
            "PENDING", "DELIVERY_UNCERTAIN", "PENDING", "SENT",
        ])

    def test_already_at_cap_and_invalid_smtp_mode_recovery(self):
        wire = self.protocols()
        with mock.patch.dict(os.environ, {"SMTP_MODE": "invalid"}):
            self.append_events(self.event(1))
            with self.assertRaisesRegex(RuntimeError, "SMTP_MODE"):
                mailer.run_once()
        with mock.patch.dict(os.environ, {"SMTP_PORT": "65536"}):
            with self.assertRaisesRegex(ValueError, "SMTP_PORT"):
                mailer.run_once()
        self.assertEqual(self.notifications(), [])
        wire.smtp_results.append(451)
        self.assertEqual(mailer.run_once()["email_state"], "FAILED_RETRYABLE")
        with mock.patch.dict(os.environ, {"ALERT_MAX_RETRIES": "1"}):
            self.assertEqual(mailer.run_once()["email_state"], "FAILED_EXHAUSTED")
            self.assertEqual(mailer.run_once()["email_state"], "NONE_SILENT")
        self.assertEqual(len(wire.messages), 1)

    def test_canonical_decoded_email_initial_reminder_and_451_retry(self):
        wire = self.protocols(http=True)
        wire.smtp_results.extend([250, 250, 451, 250])
        first = self.event(1)
        wire.clusters = [{
            "event_ids": [first["event_id"], "hallucinated"],
            "title_zh": "AI-private-title", "reason_zh": RAW_SECRET,
            "suggestion_zh": f"{RAW_PATH} /bbx-doctor",
            "severity": "MEDIUM", "summary_code": "AI_CODE",
        }]
        self.append_events(first)
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        opened, = self.inbox()
        self.assertEqual(opened["title_zh"], "AI-private-title")
        self.assertEqual(opened["suggestion_zh"], mailer.LOCAL_DIAGNOSTIC_GUIDANCE)
        self.assertEqual(wire.requests[0]["events"], [store.to_outbound_allowlist_record(first)])
        self.age_notifications(25)
        self.append_events(self.event(2))
        self.assertEqual(mailer.run_once()["email_state"], "SENT")

        mailer.append_jsonl_fsync(self.inbox_path, [{
            "op": "OPEN", "ticket_id": "tkt_dddddddddddd", "summary_code": "LEGACY_ALERT",
            "event_ids": [self.event(3)["event_id"]], "severity": "HIGH",
            "components": ["worktree", RAW_PATH], "anomaly_types": ["TOOL_EXEC_ERROR"],
            "title_zh": RAW_PATH, "reason_zh": RAW_SECRET, "suggestion_zh": "/bbx-doctor",
        }])
        self.assertEqual(mailer.run_once()["email_state"], "FAILED_RETRYABLE")
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        self.assertEqual(len(wire.messages), 4)
        for message in wire.messages:
            body = message.get_content()
            for private in (RAW_PATH, RAW_SECRET, "/bbx-doctor", str(self.root), "AI-private-title", "AI_CODE"):
                self.assertNotIn(private, body)
            self.assertIn(mailer.LOCAL_DIAGNOSTIC_GUIDANCE, body)
        self.assertIn("CODEX_NET_GATEWAY__GATE_NONZERO_EXIT", wire.messages[0].get_content())
        self.assertIn(opened["fingerprint"][:11], wire.messages[0].get_content())
        self.assertIn("提醒", wire.messages[1]["Subject"])
        self.assertIn("ANOMALY_CLUSTER", wire.messages[-1].get_content())
        self.assertNotIn("LEGACY_ALERT", wire.messages[-1].get_content())
        _, body = mailer._render_alert([{"canonical_code": "WORKTREE__PRIVATE_TOKEN"}], is_reminder=False)
        self.assertNotIn("PRIVATE_TOKEN", body)

    def test_all_anomalies_open_and_model_cannot_merge_fingerprints(self):
        wire = self.protocols(http=True)
        event_list = [
            self.event(1, atype="SUBAGENT_GUARD_DENY"),
            self.event(2, atype="TOOL_EXEC_ERROR"),
            self.event(3, atype="RECAST_ROUND"),
            self.event(4, atype="ASTRA_ESCALATION"),
            self.event(5, repo=REPO_B, atype="ASTRA_ESCALATION"),
            self.event(6, action="stage_agile", atype="ASTRA_ESCALATION"),
        ]
        wire.clusters = [{"event_ids": [e["event_id"] for e in event_list[:5]], "title_zh": "本地分析"}]
        self.append_events(*event_list)
        self.assertEqual(mailer.run_once()["new_tickets"], len(event_list))
        self.assertEqual(len(wire.messages), len(event_list))
        self.assertEqual([row["event_ids"] for row in self.inbox()], [[e["event_id"]] for e in event_list])
        self.assertEqual([row["severity"] for row in self.inbox()], ["HIGH"] + ["MEDIUM"] * 5)

    def test_triage_api_only_receives_events_for_new_tickets(self):
        wire = self.protocols(http=True)
        first, repeated, mixed_update = (self.event(i) for i in range(1, 4))
        new_group = self.event(4, repo=REPO_B)

        self.append_events(first)
        self.assertTrue(mailer.run_once()["api_called"])
        self.assertEqual(len(wire.requests), 1)
        self.assertEqual(wire.requests[0]["events"], [store.to_outbound_allowlist_record(first)])

        self.append_events(repeated)
        result = mailer.run_once()
        self.assertFalse(result["api_called"])
        self.assertEqual(result["email_state"], "SUPPRESSED_COOLDOWN")
        self.assertEqual(len(wire.requests), 1)

        self.append_events(mixed_update, new_group)
        result = mailer.run_once()
        self.assertTrue(result["api_called"])
        self.assertEqual(result["new_tickets"], 1)
        self.assertEqual(len(wire.requests), 2)
        self.assertEqual(wire.requests[-1]["events"], [store.to_outbound_allowlist_record(new_group)])
        update, opened = self.inbox()[-2:]
        self.assertEqual(update["added_event_ids"], [mixed_update["event_id"]])
        self.assertEqual(opened["event_ids"], [new_group["event_id"]])

    def test_local_legacy_id_is_accepted_without_grounding_ai_notes(self):
        wire = self.protocols(http=True)
        legacy = dict(self.event(1), event_id="evt_20261117_dayone000001")
        wire.clusters = [{"event_ids": [legacy["event_id"]], "title_zh": "猜测结果"}]
        self.append_events(legacy)
        self.assertEqual(mailer.run_once()["email_state"], "SENT")
        self.assertEqual(wire.requests[0]["events"][0]["event_id"], "")
        opened, = self.inbox()
        self.assertEqual(opened["event_ids"], [legacy["event_id"]])
        self.assertNotEqual(opened["title_zh"], "猜测结果")

    def test_merge_telemetry_is_allowlisted_at_storage_and_export(self):
        metrics = {
            "intent_source_kind": "user_confirmed", "instance_bound": True, "runs_landed": 0,
            "runs_unlanded": 2, "reviews_bound": 1, "pending_reentry": False,
        }
        private = {"excerpt": RAW_SECRET, "path": RAW_PATH, "target_ref": "refs/heads/feat/private",
                   "sha": "a" * 40}
        store.append_event(component="worktree", action="child_merge", exit_code=0, is_anomaly=False,
                           merge_telemetry={**metrics, **private}, raw_diag=RAW_SECRET)
        event, = mailer.load_jsonl(next(self.events_dir.glob("*.jsonl")))
        self.assertEqual(event["merge_telemetry"], metrics)
        self.assertEqual(event["local_only"]["raw_diag"], RAW_SECRET)

        # Also project older or externally supplied event dictionaries on read.
        event.update(private, merge_telemetry={**metrics, **private})
        outbound = store.to_outbound_allowlist_record(event)
        self.assertEqual(outbound["merge_telemetry"], metrics)
        for value in private.values():
            self.assertNotIn(value, json.dumps(outbound))

    def test_merge_telemetry_requires_exact_types_and_known_kinds(self):
        for kind in ("user_confirmed", "autopilot_accepted", "chief_summarized", "none"):
            self.assertEqual(bbx_hook_events.project_merge_telemetry({"intent_source_kind": kind}),
                             {"intent_source_kind": kind})
        self.assertEqual(bbx_hook_events.project_merge_telemetry({
            "intent_source_kind": [], "instance_bound": 1, "runs_landed": True,
            "runs_unlanded": -1, "reviews_bound": 1.0, "pending_reentry": "false",
        }), {})
        self.assertEqual(bbx_hook_events.project_merge_telemetry([{"runs_landed": 1}]), {})

    def test_python_interpreter_flags_and_release_attribution(self):
        command = "plugin/scripts/codex_net_gateway.py ensure-running"

        def classify(line):
            return bbx_hook_events.classify_post_tool("run_command", {"CommandLine": line}, "", reported_exit=7)

        for interpreter in (
            "python", "python3 -B", "env X=1 /usr/bin/python3.11 -Bu -EO -I -OO -Ssq --",
            "python3 -W ignore -X dev --check-hash-based-pycs always",
            "python3 -Wignore -Xdev --check-hash-based-pycs=default",
        ):
            self.assertEqual(classify(f"{interpreter} {command}"), (
                "codex_net_gateway", "run_command", 7, True, "GATE_NONZERO_EXIT",
            ))
        for option in ("-c", "-Bc", "-m", "-Bm", "-", "-W", "-X", "--check-hash-based-pycs"):
            script = command if option in ("-c", "-Bc", "-m", "-Bm", "-") else command.split()[0]
            self.assertEqual(classify(f"python3 {option} {script}")[0], "other")
        self.assertEqual(classify("sh ./scripts/publish-plugin-release.sh")[0], "publish_release")
        self.assertEqual(classify(f'python3 -B {command} "literal ; | &&"')[0], "codex_net_gateway")
        for suffix in ("> out", "&& true", "`printf x`"):
            self.assertEqual(classify(f"python3 -B {command} {suffix}"), ("other", "run_command", 7, False, "NONE"))
        self.assertEqual(classify(f"sh codex-bridge.sh run-worker sol {command}")[:2], ("codex_bridge", "sol_worker_run"))
        self.assertEqual(store.canonical_alert_code(RAW_PATH, "unknown"), "OTHER__TOOL_EXEC_ERROR")
        self.assertEqual(store.default_severity("GATE_NONZERO_EXIT"), "HIGH")

    def test_retention_prunes_only_consumed_unprotected_old_regular_files(self):
        expired = self.append_events(self.event(1, anomaly=False), day=self.today - dt.timedelta(days=5))
        protected_event = self.event(2)
        protected = self.append_events(protected_event, day=self.today - dt.timedelta(days=4))
        cutoff = self.append_events(self.event(3, anomaly=False), day=self.today - dt.timedelta(days=3))
        today = self.append_events(self.event(4, anomaly=False))
        partial = self.events_dir / f"{self.today - dt.timedelta(days=8)}.jsonl"
        partial.write_bytes(b'{"event_id":')
        symlink = self.events_dir / f"{self.today - dt.timedelta(days=7)}.jsonl"
        symlink.symlink_to(cutoff)
        invalid = self.events_dir / "2000-02-30.jsonl"
        invalid.touch()
        os.environ["TELEMETRY_RETENTION_DAYS"] = "0"
        self.assertEqual(mailer.run_once()["email_state"], "SKIPPED_UNCONFIGURED")
        opened, = self.inbox()
        mailer.append_jsonl_fsync(self.notif_path, [{
            "notification_id": opened["notification_id"], "state": "SENT",
            "ticket_ids": [opened["ticket_id"]], "ts": self.now.isoformat(),
        }])
        self.assertTrue(expired.is_file())
        cursor = json.loads(self.cursor_path.read_text())
        self.assertIn(expired.name, cursor["files"])
        cursor["files"][partial.name] = partial.stat().st_size + 1
        mailer.write_json_atomic(self.cursor_path, cursor)
        os.environ["TELEMETRY_RETENTION_DAYS"] = "3"
        configured_api = {"TRIAGE_API_BASE": "http://localhost", "TRIAGE_API_KEY": "mock-key"}
        with (mock.patch.dict(os.environ, configured_api), mock.patch.object(mailer, "call_triage_api") as api,
              mock.patch.object(mailer, "send_alert_email_strict_metadata") as smtp):
            self.assertEqual(mailer.run_once()["email_state"], "NONE_SILENT")
            api.assert_not_called()
            smtp.assert_not_called()
        self.assertFalse(expired.exists())
        files = json.loads(self.cursor_path.read_text())["files"]
        self.assertNotIn(expired.name, files)
        for path in (protected, today, cutoff, partial, symlink, invalid):
            self.assertTrue(path.exists(), path)
        self.assertIn(protected.name, files)
        self.assertEqual(files[partial.name], 0)

        self.cli("resolve", "--all-open")
        self.append_events(self.event(5, repo=REPO_B))
        self.assertEqual(mailer.run_once()["email_state"], "SKIPPED_UNCONFIGURED")
        self.assertFalse(protected.exists())
        self.assertNotIn(protected.name, json.loads(self.cursor_path.read_text())["files"])

    def test_role_b_list_and_batch_selectors(self):
        first = self.event(1)
        self.append_events(first, self.event(2, repo=REPO_B),
                           self.event(3, atype="RECAST_ROUND"), self.event(4, atype="ASTRA_ESCALATION"))
        mailer.run_once()
        self.append_events(self.event(5))
        mailer.run_once()
        opened = self.inbox()[0]
        mailer.append_jsonl_fsync(self.notif_path, [{
            "notification_id": opened["notification_id"], "state": "FAILED_EXHAUSTED",
            "ticket_ids": [opened["ticket_id"]], "ts": self.now.isoformat(),
        }])
        pool = self.config / "pool-stderr.log"
        gateway = self.config / "gateway/gateway.log"
        gateway.parent.mkdir()
        pool.touch()
        gateway.touch()

        config_link = self.root / "config-link"
        config_link.symlink_to(self.config, target_is_directory=True)
        with mock.patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(config_link)}):
            listing = self.cli("list")
        self.assertEqual(listing["open_count"], 4)
        ticket = next(t for t in listing["open_tickets"] if t["ticket_id"] == opened["ticket_id"])
        self.assertEqual(ticket["occurrence_count"], 2)
        self.assertEqual(ticket["event_ids"], [first["event_id"], self.event(5)["event_id"]])
        self.assertEqual(ticket["canonical_code"], opened["canonical_code"])
        self.assertEqual(ticket["first_seen_at"], first["ts"])
        self.assertEqual(ticket["last_seen_at"], self.event(5)["ts"])
        self.assertEqual(len(ticket["local_events"]), 2)
        self.assertEqual(listing["local_diag_logs"], [str(pool), str(gateway)])
        self.assertEqual(listing["exhausted_notifications"], self.notifications())
        self.assertEqual(listing["uncertain_notifications"], [])

        for selector in (
            ("--fingerprint", opened["fingerprint"]), ("--anomaly-type", "RECAST_ROUND"),
        ):
            resolved = self.cli("resolve", *selector, "--commit", "abc", "--note", "fixed")
            self.assertEqual(resolved["resolved_count"], 1)
            self.assertEqual(resolved["resolved_tickets"][0]["resolved_by_commit"], "abc")
            self.assertEqual(resolved["resolved_tickets"][0]["note"], "fixed")
        remaining = self.cli("resolve", "--all-open")
        self.assertEqual(remaining["resolved_count"], 2)
        self.assertEqual(len({row["resolved_at"] for row in remaining["resolved_tickets"]}), 1)
        self.assertEqual(self.cli("resolve", "--all-open"), {"resolved_count": 0, "resolved_tickets": []})
        self.assertEqual(self.cli("list")["open_count"], 0)

    def test_resolve_single_id_rejects_unknown_and_closed_tickets(self):
        self.append_events(self.event(1))
        mailer.run_once()
        opened, = self.inbox()
        for ticket_id in ("tkt_000000000000", opened["ticket_id"]):
            if ticket_id == opened["ticket_id"]:
                self.cli("resolve", "--ticket-id", ticket_id)
            before = self.inbox_path.read_bytes()
            with self.assertRaises(subprocess.CalledProcessError) as exc:
                self.cli("resolve", "--ticket-id", ticket_id)
            self.assertEqual(exc.exception.returncode, 2)
            self.assertIn("No open ticket", exc.exception.stderr)
            self.assertEqual(self.inbox_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
